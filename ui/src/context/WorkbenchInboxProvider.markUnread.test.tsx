/* @vitest-environment jsdom */

import { useEffect } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import type { TFunction } from 'i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { InboxFeedResult, InboxSession, WorkbenchEventHandlers } from './ApiContext';
import { BotRosterContext } from './BotRosterContext';
import { NotificationPreferencesContext } from './NotificationPreferencesContext';
import { ToastContext, type ToastContextType } from './ToastContext';
import { useWorkbenchInbox } from './WorkbenchInboxContext';
import { WorkbenchInboxProvider } from './WorkbenchInboxProvider';
import { InboxRow } from '../components/workbench/InboxRow';
import {
  DEFAULT_NOTIFICATION_PREFERENCES as preferences,
  inboxCategory,
  isCategoryLoud,
  type NotificationPreferences,
} from '../lib/notificationPreferences';
import { inboxRowStale } from '../lib/inboxPreview';

// Traps 1, 3, 4, 5 for Inbox mark-unread (`POST /api/sessions/<id>/mark-unread`):
// 1. During the 6 s "Mark all read" hold: marking a held chat unread drops it from the hold
//    without calling the server; marking a non-held read chat unread is not cleared when the hold commits.
// 3. Optimistic ownership: an older listInbox read cannot paint `1` away; mark-read right after
//    mark-unread wins (and vice versa) even when responses arrive out of order; `200` with `updated: 0`
//    adopts server maps without fault.
// 4. Native notifications (`notifications.reconcile` & Android `notifications.unread`): marking a chat
//    unread never calls reconcile and a marked-only chat (`count <= 1`) is excluded from reconcile/Android.
// 5. An older instance returning 404 (or a network error) rolls the row back silently with no toast.

const apiRef = { current: null as unknown };
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeRow(sessionId: string, unreadCount: number): InboxSession {
  return {
    session_id: sessionId,
    scope_id: null,
    project_id: 'proj_1',
    project_name: 'avibe',
    title: `Chat ${sessionId}`,
    last_activity_at: '2026-12-27T01:00:00Z',
    last_message_author: 'agent',
    preview_message_id: `msg_${sessionId}`,
    preview_text: 'Latest line',
    preview_at: '2026-12-27T01:00:00Z',
    summary: { text: 'Latest line' },
    unread_count: unreadCount,
    unread: unreadCount > 0,
  };
}

const settle = () =>
  act(async () => {
    for (let i = 0; i < 12; i += 1) await Promise.resolve();
  });

function installNativeShell(capabilities: Record<string, number>, platform: 'ios' | 'android' = 'ios') {
  const call = vi.fn(async () => null);
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform,
      shellVersion: '1.0 (1)',
      capabilities,
      call,
      on: vi.fn(() => () => undefined),
    },
  });
  return call;
}

describe('WorkbenchInboxProvider markUnread', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    delete (window as unknown as { avibeNative?: unknown }).avibeNative;
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    delete (window as unknown as { avibeNative?: unknown }).avibeNative;
  });

  function mountInbox(api: Record<string, unknown>, showToast = vi.fn()) {
    apiRef.current = api;
    let latest: ReturnType<typeof useWorkbenchInbox> | null = null;
    const Probe = () => {
      const value = useWorkbenchInbox();
      useEffect(() => {
        latest = value;
      });
      return null;
    };
    const toast = { showToast } as unknown as ToastContextType;
    const view = render(
      <ToastContext.Provider value={toast}>
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: true }, publish: () => {} }}>
          <NotificationPreferencesContext.Provider value={{ preferences, loaded: true, update: async () => true }}>
            <WorkbenchInboxProvider>
              <Probe />
            </WorkbenchInboxProvider>
          </NotificationPreferencesContext.Provider>
        </BotRosterContext.Provider>
      </ToastContext.Provider>,
    );
    return { view, inbox: () => latest!, showToast };
  }

  it('Trap 1: drops a held chat from the 6 s markAllRead hold with no server write, and keeps a newly marked non-held chat after the hold commits', async () => {
    let onDismissToast: (() => void) | undefined;
    const showToast = vi.fn((_msg, _type, _action, opts?: { onDismiss?: () => void }) => {
      onDismissToast = opts?.onDismiss;
      return () => undefined;
    });
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeRow('ses_held', 2), makeRow('ses_other_held', 1), makeRow('ses_read', 0)],
      next_cursor: null,
      unread_by_session: { ses_held: 2, ses_other_held: 1 },
      unread_total: 3,
      unread_sessions: 2,
    }));
    const markSessionRead = vi.fn(async (sessionId: string) => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: sessionId === 'ses_other_held' ? { ses_held: 2, ses_read: 1 } : {},
      marked_unread: ['ses_read'],
    }));
    const markSessionUnread = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: { ses_held: 2, ses_other_held: 1, ses_read: 1 },
      marked_unread: ['ses_read'],
    }));

    const { inbox } = mountInbox(
      {
        listInbox,
        markSessionRead,
        markSessionUnread,
        connectWorkbenchEvents: () => () => undefined,
      },
      showToast,
    );
    await settle();
    expect(inbox().unreadBySession).toEqual({ ses_held: 2, ses_other_held: 1 });

    // Start the 6 s Mark all read hold.
    act(() => {
      inbox().markAllRead();
    });
    await settle();
    expect(inbox().unreadBySession).toEqual({});
    expect(markSessionRead).not.toHaveBeenCalled();

    // 1a. Mark unread on `ses_held` (in the hold): takes it out of the hold immediately, NO server write!
    await act(async () => {
      const ok = await inbox().markUnread?.('ses_held');
      expect(ok).toBe(true);
    });
    expect(markSessionUnread).not.toHaveBeenCalled();
    expect(inbox().unreadBySession).toEqual({ ses_held: 2 });

    // 1b. Mark unread on `ses_read` (was already read, NOT in the hold): writes mark-unread!
    await act(async () => {
      const ok = await inbox().markUnread?.('ses_read');
      expect(ok).toBe(true);
    });
    expect(markSessionUnread).toHaveBeenCalledTimes(1);
    expect(markSessionUnread).toHaveBeenCalledWith('ses_read', { handleError: false });
    expect(inbox().unreadBySession).toEqual({ ses_held: 2, ses_read: 1 });
    expect(inbox().markedUnread?.has('ses_read')).toBe(true);

    // Hold finishes (6 s toast dismisses): ONLY `ses_other_held` is marked read; neither `ses_held` nor `ses_read` is cleared!
    await act(async () => {
      onDismissToast?.();
    });
    await settle();
    expect(markSessionRead).toHaveBeenCalledTimes(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_other_held', 'msg_ses_other_held', { handleError: false });
    expect(inbox().unreadBySession).toEqual({ ses_held: 2, ses_read: 1 });
    expect(inbox().markedUnread?.has('ses_read')).toBe(true);
  });

  it('Trap 1c: clicking markAllRead while a markUnread is still in flight includes that session in the hold and clears it on commit', async () => {
    let onDismissToast: (() => void) | undefined;
    const showToast = vi.fn((_msg, _type, _action, opts?: { onDismiss?: () => void }) => {
      onDismissToast = opts?.onDismiss;
      return () => undefined;
    });
    const pendingUnread = deferred<{
      updated: number;
      unread_counts: Record<string, number>;
      unread_by_session: Record<string, number>;
      marked_unread: string[];
    }>();
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeRow('ses_read', 0)],
      next_cursor: null,
      unread_by_session: {},
      unread_total: 0,
      unread_sessions: 0,
    }));
    const markSessionRead = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: {},
      marked_unread: [],
    }));
    const markSessionUnread = vi.fn().mockReturnValueOnce(pendingUnread.promise);

    const { inbox } = mountInbox(
      {
        listInbox,
        markSessionRead,
        markSessionUnread,
        connectWorkbenchEvents: () => () => undefined,
      },
      showToast,
    );
    await settle();

    // Mark ses_read unread (request stays in flight), then immediately click Mark all read.
    act(() => {
      void inbox().markUnread?.('ses_read');
    });
    expect(inbox().unreadBySession).toEqual({ ses_read: 1 });
    act(() => {
      inbox().markAllRead();
    });
    expect(inbox().unreadBySession).toEqual({});

    // The earlier markUnread settles while the hold is active -> row stays hidden at 0.
    await act(async () => {
      pendingUnread.resolve({
        updated: 1,
        unread_counts: {},
        unread_by_session: { ses_read: 1 },
        marked_unread: ['ses_read'],
      });
      await pendingUnread.promise;
    });
    await settle();
    expect(inbox().unreadBySession).toEqual({});

    // Hold commits -> markSessionRead is sent for ses_read!
    await act(async () => {
      onDismissToast?.();
    });
    await settle();
    expect(markSessionRead).toHaveBeenCalledTimes(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_read', 'msg_ses_read', { handleError: false });
    expect(inbox().unreadBySession).toEqual({});
  });

  it('Trap 1d: preserves a new real unread reply that replaces a held manual unread mark (count stays 1)', async () => {
    let onDismissToast: (() => void) | undefined;
    let handlers: WorkbenchEventHandlers | null = null;
    const showToast = vi.fn((_msg, _type, _action, opts?: { onDismiss?: () => void }) => {
      onDismissToast = opts?.onDismiss;
      return () => undefined;
    });
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      // Unloaded manually marked chat (not in first page -> no untilMessageId) plus another held chat.
      sessions: [makeRow('ses_other', 2)],
      next_cursor: null,
      unread_by_session: { ses_manual: 1, ses_other: 2 },
      marked_unread: ['ses_manual'],
      unread_total: 3,
      unread_sessions: 2,
    }));
    const markSessionRead = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: { ses_manual: 1 },
      marked_unread: [],
    }));

    const { inbox } = mountInbox(
      {
        listInbox,
        markSessionRead,
        markSessionUnread: vi.fn(),
        connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
          handlers = next;
          return () => undefined;
        },
      },
      showToast,
    );
    await settle();

    // Mark all read puts both ses_manual (manual mark) and ses_other in the 6 s hold.
    act(() => {
      inbox().markAllRead();
    });
    expect(inbox().unreadBySession).toEqual({});

    // A real unread reply arrives in ses_manual during the hold: count stays 1, but
    // the server drops ses_manual from `marked_unread` (or emits inbox.session.updated).
    act(() => {
      handlers?.onInboxUnreadChanged?.({
        session_id: 'ses_manual',
        unread_counts: {},
        unread_by_session: { ses_manual: 1, ses_other: 2 },
        marked_unread: [],
      });
    });
    await settle();
    // Real reply is immediately visible (not hidden by the manual-mark hold).
    expect(inbox().unreadBySession).toEqual({ ses_manual: 1 });

    // When the hold commits, ses_manual is NOT marked read (the new reply is preserved!).
    await act(async () => {
      onDismissToast?.();
    });
    await settle();
    expect(markSessionRead).toHaveBeenCalledTimes(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_other', 'msg_ses_other', { handleError: false });
    expect(inbox().unreadBySession).toEqual({ ses_manual: 1 });
  });

  it('Trap 3: optimistic ownership fences older listInbox reads, serializes opposite markRead <-> markUnread writes on the wire, and accepts updated: 0 cleanly', async () => {
    const staleRefresh = deferred<InboxFeedResult>();
    const listInbox = vi
      .fn<() => Promise<InboxFeedResult>>()
      .mockResolvedValueOnce({
        sessions: [makeRow('ses_a', 0), makeRow('ses_b', 1)],
        next_cursor: null,
        unread_by_session: { ses_b: 1 },
        unread_total: 1,
        unread_sessions: 1,
      })
      .mockReturnValueOnce(staleRefresh.promise);

    const callOrder: string[] = [];
    const unreadOp = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const readOp = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const markSessionUnread = vi.fn(() => {
      callOrder.push('unread');
      return unreadOp.promise;
    });
    const markSessionRead = vi.fn(() => {
      callOrder.push('read');
      return readOp.promise;
    });

    const { inbox, showToast } = mountInbox({
      listInbox,
      markSessionRead,
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    });
    await settle();

    // Start a refresh BEFORE markUnread, then markUnread optimistically shows 1.
    act(() => {
      void inbox().refresh();
    });
    act(() => {
      void inbox().markUnread?.('ses_a');
    });
    expect(inbox().unreadBySession.ses_a).toBe(1);
    expect(inbox().markedUnread?.has('ses_a')).toBe(true);

    // Older refresh resolves with ses_a = 0 -> must NOT paint the optimistic 1 away!
    await act(async () => {
      staleRefresh.resolve({
        sessions: [makeRow('ses_a', 0), makeRow('ses_b', 1)],
        next_cursor: null,
        unread_by_session: { ses_b: 1 },
        unread_total: 1,
        unread_sessions: 1,
      });
      await staleRefresh.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_a).toBe(1);
    expect(inbox().markedUnread?.has('ses_a')).toBe(true);

    // Mark read right after mark unread -> UI flips to 0 immediately, and markSessionRead
    // waits on the wire until markSessionUnread settles so the server persists READ last!
    act(() => {
      void inbox().markRead('ses_a');
    });
    expect(inbox().unreadBySession.ses_a ?? 0).toBe(0);
    expect(callOrder).toEqual(['unread']);
    await act(async () => {
      unreadOp.resolve({ updated: 1, unread_counts: {}, unread_by_session: { ses_a: 1, ses_b: 1 }, marked_unread: ['ses_a'] });
      await unreadOp.promise;
    });
    await settle();
    expect(callOrder).toEqual(['unread', 'read']);
    await act(async () => {
      readOp.resolve({ updated: 1, unread_counts: {}, unread_by_session: { ses_b: 1 }, marked_unread: [] });
      await readOp.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_a ?? 0).toBe(0);
    expect(inbox().markedUnread?.has('ses_a')).toBe(false);

    // Reverse race: markUnread right after markRead -> UI flips to 1 immediately, and
    // markSessionUnread waits on the wire until markSessionRead settles so UNREAD wins durably!
    callOrder.length = 0;
    const readOp2 = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const unreadOp2 = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    markSessionRead.mockImplementationOnce(() => {
      callOrder.push('read');
      return readOp2.promise;
    });
    markSessionUnread.mockImplementationOnce(() => {
      callOrder.push('unread');
      return unreadOp2.promise;
    });

    act(() => {
      void inbox().markRead('ses_b');
      void inbox().markUnread?.('ses_b');
    });
    expect(inbox().unreadBySession.ses_b).toBe(1);
    expect(callOrder).toEqual(['read']);
    await act(async () => {
      readOp2.resolve({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });
      await readOp2.promise;
    });
    await settle();
    expect(callOrder).toEqual(['read', 'unread']);
    await act(async () => {
      unreadOp2.resolve({ updated: 0, unread_counts: {}, unread_by_session: { ses_b: 1 }, marked_unread: ['ses_b'] });
      await unreadOp2.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_b).toBe(1);
    expect(inbox().markedUnread?.has('ses_b')).toBe(true);
    expect(showToast).not.toHaveBeenCalled();
  });

  it('Trap 3b: a second same-kind write behind a waiting write still waits for the still-open opposite write (U -> R1 -> R2 and R -> U1 -> U2)', async () => {
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeRow('ses_a', 0), makeRow('ses_b', 1)],
      next_cursor: null,
      unread_by_session: { ses_b: 1 },
      unread_total: 1,
      unread_sessions: 1,
    }));

    const wireOrder: string[] = [];
    const u1 = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const rFinal = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const markSessionUnread = vi.fn(() => {
      wireOrder.push('unread');
      return u1.promise;
    });
    const markSessionRead = vi.fn((_id: string, untilId?: string) => {
      wireOrder.push(`read:${untilId ?? 'all'}`);
      return rFinal.promise;
    });

    const { inbox } = mountInbox({
      listInbox,
      markSessionRead,
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    });
    await settle();

    // U held open, then R1 and R2 arrive back-to-back: NEITHER R1 nor R2 may fire before U finishes!
    act(() => {
      void inbox().markUnread?.('ses_a');
      void inbox().markRead('ses_a', 'msg_1');
      void inbox().markRead('ses_a', 'msg_2');
    });
    expect(wireOrder).toEqual(['unread']);

    // Once U resolves, R1 is skipped as superseded and ONLY R2 goes out on the wire!
    await act(async () => {
      u1.resolve({ updated: 1, unread_counts: {}, unread_by_session: { ses_a: 1, ses_b: 1 }, marked_unread: ['ses_a'] });
      await u1.promise;
    });
    await settle();
    expect(wireOrder).toEqual(['unread', 'read:msg_2']);
    await act(async () => {
      rFinal.resolve({ updated: 1, unread_counts: {}, unread_by_session: { ses_b: 1 }, marked_unread: [] });
      await rFinal.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_a ?? 0).toBe(0);

    // Mirror: R held open, then U1 and U2 arrive -> wire order is strictly R, then U2.
    wireOrder.length = 0;
    const rSlow = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const uFinal = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    markSessionRead.mockImplementationOnce(() => {
      wireOrder.push('read');
      return rSlow.promise;
    });
    markSessionUnread.mockImplementationOnce(() => {
      wireOrder.push('unread');
      return uFinal.promise;
    });

    act(() => {
      void inbox().markRead('ses_b');
      void inbox().markUnread?.('ses_b');
      void inbox().markUnread?.('ses_b');
    });
    expect(wireOrder).toEqual(['read']);
    await act(async () => {
      rSlow.resolve({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });
      await rSlow.promise;
    });
    await settle();
    expect(wireOrder).toEqual(['read', 'unread']);
    await act(async () => {
      uFinal.resolve({ updated: 1, unread_counts: {}, unread_by_session: { ses_b: 1 }, marked_unread: ['ses_b'] });
      await uFinal.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_b).toBe(1);

    // Predecessor succeeds -> queued opposite successor fails: rolls back to the predecessor's
    // persisted state (read = 0), NOT the stale pre-predecessor count (1)!
    const rOk = deferred<{ updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number>; marked_unread: string[] }>();
    const uFail = deferred<{ detail: string }>();
    markSessionRead.mockImplementationOnce(() => rOk.promise);
    markSessionUnread.mockImplementationOnce(() => uFail.promise as never);

    act(() => {
      void inbox().markRead('ses_b');
      void inbox().markUnread?.('ses_b');
    });
    expect(inbox().unreadBySession.ses_b).toBe(1);
    await act(async () => {
      rOk.resolve({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });
      await rOk.promise;
    });
    await settle();
    await act(async () => {
      uFail.resolve({ detail: 'Not Found' });
      await uFail.promise;
    });
    await settle();
    expect(inbox().unreadBySession.ses_b ?? 0).toBe(0);
    expect(inbox().markedUnread?.has('ses_b')).toBe(false);
  });

  it('Trap 4: markUnread does not call notifications.reconcile, and marked-only chats are excluded from reconcile and Android local notifications', async () => {
    const iosCall = installNativeShell({ notifications: 1, badge: 1 }, 'ios');
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeRow('ses_marked', 0), makeRow('ses_real', 2)],
      next_cursor: null,
      unread_by_session: { ses_marked: 1, ses_real: 2 },
      marked_unread: ['ses_marked'],
      unread_total: 3,
      unread_sessions: 2,
    }));
    const markSessionUnread = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: { ses_marked: 1, ses_real: 2, ses_new_mark: 1 },
      marked_unread: ['ses_marked', 'ses_new_mark'],
    }));

    const { inbox } = mountInbox({
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0, unread_counts: {} })),
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    });
    await settle();

    const reconciles = () =>
      (iosCall.mock.calls as unknown as [string, { unreadSessions: string[] }][])
        .filter(([method]) => method === 'notifications.reconcile')
        .map(([, params]) => params.unreadSessions);

    // Initial listInbox had `ses_marked` (count 1, in marked_unread) and `ses_real` (count 2):
    // ONLY `ses_real` is sent to notifications.reconcile!
    expect(reconciles()).toEqual([['ses_real']]);
    // Meanwhile `ses_marked` still shows 1 in the Inbox UI and does not trigger stale reread.
    expect(inbox().unreadBySession).toEqual({ ses_marked: 1, ses_real: 2 });
    expect(inboxRowStale(makeRow('ses_marked', 0), 1, true)).toBe(false);
    expect(listInbox).toHaveBeenCalledTimes(1);

    // Calling markUnread on `ses_new_mark` must NOT invoke notifications.reconcile at all.
    iosCall.mockClear();
    await act(async () => {
      await inbox().markUnread?.('ses_new_mark');
    });
    expect(reconciles()).toEqual([]);

    // Android local notifications also omit marked-only sessions, including during a 6 s markAllRead hold.
    cleanup();
    const androidCall = installNativeShell({ localNotifications: 1 }, 'android');
    const { inbox: androidInbox } = mountInbox({
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0, unread_counts: {} })),
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    });
    await settle();
    const readAndroidCounts = () =>
      (androidCall.mock.calls as unknown as [string, { counts: Record<string, number> }][])
        .filter(([method]) => method === 'notifications.unread')
        .map(([, params]) => params.counts);
    expect(readAndroidCounts().at(-1)).toEqual({ ses_real: 2 });

    // Clicking markAllRead holds `ses_marked` in the 6 s Undo window -> Android snapshot must STILL omit `ses_marked`!
    act(() => {
      androidInbox().markAllRead();
    });
    await settle();
    expect(readAndroidCounts().at(-1)).toEqual({ ses_real: 2 });
  });

  it('Trap 5: rolls back silently with no toast when an older instance answers 404 or the request fails', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeRow('ses_old', 0)],
      next_cursor: null,
      unread_by_session: {},
      unread_total: 0,
      unread_sessions: 0,
    }));
    // With handleError: false, a 404 returns the error payload without `updated` / `unread_by_session`.
    const markSessionUnread = vi
      .fn()
      .mockResolvedValueOnce({ detail: 'Not Found' })
      .mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const { inbox, showToast } = mountInbox({
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0, unread_counts: {} })),
      markSessionUnread,
      connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
        handlers = next;
        return () => undefined;
      },
    });
    await settle();
    void handlers;

    // 404 from older instance -> returns false, rolls back to 0, no toast.
    let result = true;
    await act(async () => {
      result = (await inbox().markUnread?.('ses_old')) ?? true;
    });
    expect(result).toBe(false);
    expect(inbox().unreadBySession.ses_old ?? 0).toBe(0);
    expect(inbox().markedUnread?.has('ses_old')).toBe(false);
    expect(showToast).not.toHaveBeenCalled();

    // Network rejection -> returns false, rolls back to 0, no toast.
    await act(async () => {
      result = (await inbox().markUnread?.('ses_old')) ?? true;
    });
    expect(result).toBe(false);
    expect(inbox().unreadBySession.ses_old ?? 0).toBe(0);
    expect(inbox().markedUnread?.has('ses_old')).toBe(false);
    expect(showToast).not.toHaveBeenCalled();
  });

  it('counts an unloaded partner topic marked unread under bots using server category_by_session (not roster)', async () => {
    const botsOnlyPrefs: NotificationPreferences = { enabled: true, bots: true, sessions: false };
    const sessionsOnlyPrefs: NotificationPreferences = { enabled: true, bots: false, sessions: true };
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [],
      next_cursor: null,
      unread_by_session: {},
      category_by_session: {},
      marked_unread: [],
      unread_total: 0,
      unread_sessions: 0,
    }));
    const markSessionUnread = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: { top_partner_unloaded: 1 },
      category_by_session: { top_partner_unloaded: 'bot' as const },
      marked_unread: ['top_partner_unloaded'],
    }));
    apiRef.current = {
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0, unread_counts: {} })),
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    };

    let latest: ReturnType<typeof useWorkbenchInbox> | null = null;
    const Probe = () => {
      const value = useWorkbenchInbox();
      useEffect(() => {
        latest = value;
      });
      return null;
    };
    const renderWithPrefs = (prefs: NotificationPreferences) => (
      <ToastContext.Provider value={{ showToast: vi.fn() } as unknown as ToastContextType}>
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(['ses_main_bot']), known: true }, publish: () => {} }}>
          <NotificationPreferencesContext.Provider value={{ preferences: prefs, loaded: true, update: async () => true }}>
            <WorkbenchInboxProvider>
              <Probe />
            </WorkbenchInboxProvider>
          </NotificationPreferencesContext.Provider>
        </BotRosterContext.Provider>
      </ToastContext.Provider>
    );

    const view = render(renderWithPrefs(botsOnlyPrefs));
    await settle();
    expect(latest!.badgeTotal).toBe(0);

    // Mark an unloaded partner topic (NOT in roster.sessionIds) unread -> counts under bots immediately!
    await act(async () => {
      await latest!.markUnread?.('top_partner_unloaded');
    });
    await settle();
    expect(latest!.unreadBySession).toEqual({ top_partner_unloaded: 1 });
    expect(latest!.categoryBySession?.top_partner_unloaded).toBe('bot');
    expect(latest!.badgeTotal).toBe(1);

    // With bots muted and sessions loud, the same marked partner topic contributes 0 to badgeTotal.
    view.rerender(renderWithPrefs(sessionsOnlyPrefs));
    await settle();
    expect(latest!.badgeTotal).toBe(0);
  });

  it('keeps a marked partner topic in a muted category grey (quiet) via server category_by_session', async () => {
    const mutedBotsPrefs: NotificationPreferences = { enabled: true, bots: false, sessions: true };
    const topicRow: InboxSession = {
      ...makeRow('top_partner_muted', 0),
      // Deliberately omit row.category so InboxRow depends on categoryBySession from the server.
      category: undefined,
    };
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [topicRow],
      next_cursor: null,
      unread_by_session: {},
      category_by_session: {},
      marked_unread: [],
      unread_total: 0,
      unread_sessions: 0,
    }));
    const markSessionUnread = vi.fn(async () => ({
      updated: 1,
      unread_counts: {},
      unread_by_session: { top_partner_muted: 1 },
      category_by_session: { top_partner_muted: 'bot' as const },
      marked_unread: ['top_partner_muted'],
    }));
    apiRef.current = {
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0, unread_counts: {} })),
      markSessionUnread,
      connectWorkbenchEvents: () => () => undefined,
    };

    const t = ((key: string) => key) as unknown as TFunction;
    let latest: ReturnType<typeof useWorkbenchInbox> | null = null;
    const RowProbe = () => {
      const inbox = useWorkbenchInbox();
      useEffect(() => {
        latest = inbox;
      });
      const row = inbox.inboxSessions[0];
      if (!row) return null;
      const category = row.category ?? inboxCategory(row.session_id, new Set(['ses_main_bot']), inbox.categoryBySession);
      return (
        <InboxRow
          session={row}
          unread={inbox.unreadBySession[row.session_id] ?? 0}
          markedUnread={inbox.markedUnread?.has(row.session_id) ?? false}
          quiet={!isCategoryLoud(mutedBotsPrefs, category)}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={() => undefined}
          onMarkUnread={(id) => void inbox.markUnread?.(id)}
        />
      );
    };

    const { container } = render(
      <MemoryRouter>
        <ToastContext.Provider value={{ showToast: vi.fn() } as unknown as ToastContextType}>
          <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(['ses_main_bot']), known: true }, publish: () => {} }}>
            <NotificationPreferencesContext.Provider value={{ preferences: mutedBotsPrefs, loaded: true, update: async () => true }}>
              <WorkbenchInboxProvider>
                <RowProbe />
              </WorkbenchInboxProvider>
            </NotificationPreferencesContext.Provider>
          </BotRosterContext.Provider>
        </ToastContext.Provider>
      </MemoryRouter>,
    );
    await settle();

    await act(async () => {
      await latest!.markUnread?.('top_partner_muted');
    });
    await settle();

    const pill = container.querySelector<HTMLElement>('[data-unread-count]');
    expect(pill?.textContent).toBe('1');
    // Muted category (`bots: false`) draws grey (quiet), NOT mint!
    expect(pill?.className).toContain('bg-foreground/[0.18]');
    expect(pill?.className).not.toContain('bg-mint');
  });
});
