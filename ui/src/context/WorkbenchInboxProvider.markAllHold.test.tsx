// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ApiContextType, InboxSession, WorkbenchEventHandlers } from './ApiContext';
import { BotRosterContext } from './BotRosterContext';
import { NotificationPreferencesContext } from './NotificationPreferencesContext';
import { ToastProvider } from './ToastProvider';
import { useWorkbenchInbox } from './WorkbenchInboxContext';
import { WorkbenchInboxProvider } from './WorkbenchInboxProvider';
import { DEFAULT_NOTIFICATION_PREFERENCES } from '../lib/notificationPreferences';

const apiRef = vi.hoisted(() => ({ current: null as unknown as ApiContextType }));
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

vi.mock('i18next', () => ({ default: { t: (key: string) => key } }));
vi.mock('../lib/faviconBadge', () => ({ syncFaviconBadge: vi.fn() }));
vi.mock('../lib/native', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/native')>()),
  hasAndroidLocalNotifications: () => false,
  hasNativeCapability: () => false,
  reconcileNativeNotifications: vi.fn(),
  setNativeBadge: () => false,
  syncAndroidLocalNotifications: vi.fn(),
  watchNativeCompatibilityReady: () => () => {},
}));

import { syncFaviconBadge } from '../lib/faviconBadge';

const row = (id: string, unread: number, previewMessageId?: string | null): InboxSession => ({
  session_id: id,
  scope_id: null,
  project_id: null,
  project_name: null,
  title: `Topic ${id}`,
  last_activity_at: '2026-12-26T10:00:00Z',
  last_message_author: 'agent',
  preview_text: `Preview ${id}`,
  preview_at: '2026-12-26T10:00:00Z',
  preview_message_id: previewMessageId,
  unread_count: unread,
  unread: unread > 0,
});

describe('WorkbenchInboxProvider markAllRead 6 s hold with Undo', () => {
  let handlers: WorkbenchEventHandlers | null = null;
  let setAppBadge: ReturnType<typeof vi.fn>;
  let clearAppBadge: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vi.useFakeTimers();
    handlers = null;
    vi.mocked(syncFaviconBadge).mockClear();
    setAppBadge = vi.fn().mockResolvedValue(undefined);
    clearAppBadge = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'setAppBadge', { configurable: true, value: setAppBadge });
    Object.defineProperty(navigator, 'clearAppBadge', { configurable: true, value: clearAppBadge });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  function mountInbox(
    initialRows: InboxSession[],
    initialUnread: Record<string, number>,
    markSessionRead = vi.fn(async (sid: string) => ({ updated: 1, unread_counts: {}, unread_by_session: { ...initialUnread, [sid]: 0 } })),
  ) {
    let latest: ReturnType<typeof useWorkbenchInbox> | null = null;
    const listInbox = vi.fn(async () => ({
      sessions: initialRows,
      next_cursor: null,
      unread_by_session: initialUnread,
      unread_total: Object.values(initialUnread).reduce((a, b) => a + b, 0),
      unread_sessions: Object.values(initialUnread).filter((n) => n > 0).length,
    }));
    const api = {
      listInbox,
      markSessionRead,
      connectWorkbenchEvents: (h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => { handlers = null; };
      },
    } as unknown as ApiContextType;

    const Probe = () => {
      const inbox = useWorkbenchInbox();
      latest = inbox;
      return (
        <div>
          <span data-testid="total">{inbox.totalUnread}</span>
          <span data-testid="sessions">{inbox.unreadSessions}</span>
          <span data-testid="badge">{inbox.badgeTotal}</span>
          <button type="button" onClick={() => inbox.markAllRead?.()}>MarkAll</button>
          <button type="button" onClick={() => inbox.commitMarkAllRead?.()}>Commit</button>
        </div>
      );
    };

    apiRef.current = api;

    const view = render(
      <ToastProvider>
        <NotificationPreferencesContext.Provider value={{ preferences: DEFAULT_NOTIFICATION_PREFERENCES, loaded: true, update: async () => true }}>
          <BotRosterContext.Provider value={{ roster: { known: true, sessionIds: new Set() }, publish: () => {} }}>
            <WorkbenchInboxProvider>
              <Probe />
            </WorkbenchInboxProvider>
          </BotRosterContext.Provider>
        </NotificationPreferencesContext.Provider>
      </ToastProvider>,
    );
    return { view, listInbox, markSessionRead, inbox: () => latest! };
  }

  it('clears in-app counts & favicon at tap, keeps OS app badge at server count, handles server news + new reply + undo', async () => {
    const { markSessionRead, inbox } = mountInbox(
      [row('ses_a', 3, 'msg_a3')],
      { ses_a: 3 },
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(screen.getByTestId('total').textContent).toBe('3');
    expect(setAppBadge).toHaveBeenLastCalledWith(3);
    expect(syncFaviconBadge).toHaveBeenLastCalledWith(3);

    setAppBadge.mockClear();
    clearAppBadge.mockClear();

    // Tap Mark all read: in-app counts & favicon drop to 0, no server write yet, OS app badge stays untouched.
    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    expect(screen.getByTestId('total').textContent).toBe('0');
    expect(screen.getByTestId('sessions').textContent).toBe('0');
    expect(screen.getByTestId('badge').textContent).toBe('0');
    expect(syncFaviconBadge).toHaveBeenLastCalledWith(0);
    expect(clearAppBadge).not.toHaveBeenCalled();
    expect(markSessionRead).not.toHaveBeenCalled();
    expect(screen.getByRole('status')).toBeTruthy();

    // Server event still reporting 3 does not bring count back.
    act(() => { handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 3 } }); });
    expect(inbox().unreadBySession).toEqual({});

    // A new reply arrives (4): shows 1 on top.
    act(() => { handlers?.onInboxSessionUpdated?.(row('ses_a', 4, 'msg_a4')); });
    expect(inbox().unreadBySession).toEqual({ ses_a: 1 });
    expect(screen.getByTestId('total').textContent).toBe('1');

    // Undo restores the server's current count (4, not 3) and writes nothing.
    fireEvent.click(screen.getByRole('button', { name: 'common.undo' }));
    expect(inbox().unreadBySession).toEqual({ ses_a: 4 });
    expect(markSessionRead).not.toHaveBeenCalled();
  });

  it('commits with preview_message_id on toast timeout, skips unloaded sessions with new replies, and restores on failure', async () => {
    const serverUnread: Record<string, number> = { ses_a: 2, ses_far: 2, ses_ok: 1 };
    const markSessionRead = vi.fn(async (sid: string) => {
      if (sid === 'ses_ok') return { error: 'unavailable' } as unknown as { updated: number; unread_counts: Record<string, number> };
      delete serverUnread[sid];
      return { updated: 1, unread_counts: {}, unread_by_session: { ...serverUnread } };
    });
    const { inbox } = mountInbox(
      [row('ses_a', 2, 'msg_a2')],
      { ses_a: 2, ses_far: 2, ses_ok: 1 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    expect(inbox().totalUnread).toBe(0);

    // New reply arrives on loaded ses_a (2 -> 3) AND on unloaded ses_far (2 -> 3).
    serverUnread.ses_a = 3;
    serverUnread.ses_far = 3;
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 3, ses_far: 3, ses_ok: 1 } });
    });
    expect(inbox().unreadBySession).toEqual({ ses_a: 1, ses_far: 1 });

    // Toast expires after 6 s: commits ses_a with untilMessageId='msg_a2', commits ses_ok without until,
    // and skips ses_far (unloaded + new reply arrived -> never sends unbounded mark-read).
    await act(async () => {
      vi.advanceTimersByTime(6000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(markSessionRead).toHaveBeenCalledTimes(2);
    expect(markSessionRead).toHaveBeenCalledWith('ses_a', 'msg_a2', { handleError: false });
    expect(markSessionRead).toHaveBeenCalledWith('ses_ok', undefined, { handleError: false });
    // ses_ok failed -> restored as unread (1); ses_far skipped -> stays unread (3).
    expect(inbox().unreadBySession.ses_ok).toBe(1);
    expect(inbox().unreadBySession.ses_far).toBe(3);
  });

  it('commits and dismisses toast on navigation, avoids double-write when opened directly, joins second tap, and marks nothing on unmount', async () => {
    const markSessionRead = vi.fn(async (sid: string) => ({ updated: 1, unread_counts: {}, unread_by_session: sid === 'ses_a' ? { ses_b: 1 } : {} }));
    const { view, inbox } = mountInbox(
      [row('ses_a', 1, 'msg_a1'), row('ses_b', 1, 'msg_b1')],
      { ses_a: 1, ses_b: 1 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    // Opening ses_a directly marks ses_a once and drops it from the hold.
    await act(async () => { await inbox().markRead('ses_a'); });
    expect(markSessionRead).toHaveBeenCalledTimes(1);

    // New conversation ses_c becomes unread; second tap on MarkAll joins the same hold (one toast).
    act(() => { handlers?.onInboxSessionUpdated?.(row('ses_c', 2, 'msg_c2')); });
    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    expect(screen.getAllByRole('status')).toHaveLength(1);

    // Navigating away commits ses_b and ses_c (NOT ses_a again) and dismisses the toast.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Commit' }));
      await Promise.resolve();
    });
    expect(screen.queryByRole('status')).toBeNull();
    expect(markSessionRead).toHaveBeenCalledTimes(3);
    expect(markSessionRead).toHaveBeenCalledWith('ses_b', 'msg_b1', { handleError: false });
    expect(markSessionRead).toHaveBeenCalledWith('ses_c', 'msg_c2', { handleError: false });

    // Unmounting while a hold is active marks nothing.
    markSessionRead.mockClear();
    act(() => { handlers?.onInboxSessionUpdated?.(row('ses_d', 1, 'msg_d1')); });
    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    view.unmount();
    act(() => { vi.advanceTimersByTime(10_000); });
    expect(markSessionRead).not.toHaveBeenCalled();
  });

  it('preserves pending-read identity across whole-map updates on failure and success', async () => {
    // (a) Write fails after a whole-map refresh arrives mid-write -> newest count is restored.
    let resolveFail!: (value: { error: string }) => void;
    const markSessionRead = vi.fn(() => new Promise<{ error: string }>((resolve) => {
      resolveFail = resolve;
    }));
    const { inbox } = mountInbox(
      [row('ses_a', 2, 'msg_a2')],
      { ses_a: 2 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    const failPromise = inbox().markRead('ses_a');
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 5 } });
    });
    expect(inbox().unreadBySession.ses_a).toBeUndefined();
    await act(async () => {
      resolveFail({ error: 'unavailable' });
      await failPromise;
    });
    expect(inbox().unreadBySession.ses_a).toBe(5);

    // (b) Write succeeds after a whole-map refresh arrives mid-write -> note is removed and next reply shows.
    let resolveOk!: (value: { updated: number; unread_counts: Record<string, number>; unread_by_session: Record<string, number> }) => void;
    markSessionRead.mockImplementationOnce((() => new Promise((resolve) => {
      resolveOk = resolve;
    })) as never);
    const okPromise = inbox().markRead('ses_a');
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 5 } });
    });
    await act(async () => {
      resolveOk({ updated: 1, unread_counts: {}, unread_by_session: {} });
      await okPromise;
    });
    expect(inbox().unreadBySession.ses_a).toBeUndefined();

    // A subsequent whole-map refresh reporting a new reply must NOT be suppressed by an orphaned pending note.
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 1 } });
    });
    expect(inbox().unreadBySession.ses_a).toBe(1);
  });

  it('never flickers a held row to 0 during bounded commit or on a map-less success answer', async () => {
    let resolveCommit!: (value: { updated: number; unread_counts: Record<string, number> }) => void;
    const markSessionRead = vi.fn(() => new Promise<{ updated: number; unread_counts: Record<string, number> }>((resolve) => {
      resolveCommit = resolve;
    }));
    const { inbox } = mountInbox(
      [row('ses_a', 3, 'msg_a3')],
      { ses_a: 3 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    // Hold clears 3; a new reply arrives (3 -> 4), so row shows 1.
    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 4 } });
    });
    expect(inbox().unreadBySession.ses_a).toBe(1);

    // Commit fires markSessionRead('ses_a', 'msg_a3'): while in flight, row MUST stay 1 (never 0).
    const seen: Array<number | undefined> = [];
    fireEvent.click(screen.getByRole('button', { name: 'Commit' }));
    seen.push(inbox().unreadBySession.ses_a);
    expect(inbox().unreadBySession.ses_a).toBe(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_a', 'msg_a3', { handleError: false });

    // Even if a server map arrives mid-write (still 4), row remains 1.
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_a: 4 } });
    });
    seen.push(inbox().unreadBySession.ses_a);
    expect(inbox().unreadBySession.ses_a).toBe(1);

    // Server answers success WITHOUT unread_by_session map -> row STILL stays 1 (never drops to 0).
    await act(async () => {
      resolveCommit({ updated: 1, unread_counts: {} });
      await Promise.resolve();
    });
    seen.push(inbox().unreadBySession.ses_a);
    expect(seen).toEqual([1, 1, 1]);
  });

  it('treats a stale row (server count > row unread_count) as unloaded with no until_message_id', async () => {
    const markSessionRead = vi.fn(async () => ({ updated: 1, unread_counts: {}, unread_by_session: { ses_stale_new: 4 } }));
    // Row snapshot only knows unread_count=1 (preview_message_id='msg_old_1'), while server already has 3 unread.
    const { inbox } = mountInbox(
      [row('ses_stale', 1, 'msg_old_1'), row('ses_stale_new', 1, 'msg_old_2')],
      { ses_stale: 3, ses_stale_new: 3 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    // ses_stale gets no further reply during hold; ses_stale_new gets a new reply (3 -> 4).
    act(() => {
      handlers?.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { ses_stale: 3, ses_stale_new: 4 } });
    });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Commit' }));
      await Promise.resolve();
    });
    // ses_stale commits WITHOUT untilMessageId (never sends stale msg_old_1);
    // ses_stale_new skips writing because it had no trusted untilMessageId and a new reply arrived.
    expect(markSessionRead).toHaveBeenCalledTimes(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_stale', undefined, { handleError: false });
    expect(inbox().unreadBySession.ses_stale_new).toBe(4);
  });

  it('reprojects server unread counts immediately when authorization changes cancel a hold and the replacement read fails', async () => {
    const markSessionRead = vi.fn(async () => ({ updated: 1, unread_counts: {}, unread_by_session: {} }));
    const { listInbox, inbox } = mountInbox(
      [row('ses_a', 2, 'msg_a2')],
      { ses_a: 2 },
      markSessionRead,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });

    fireEvent.click(screen.getByRole('button', { name: 'MarkAll' }));
    expect(inbox().unreadBySession).toEqual({});
    expect(screen.getByRole('status')).toBeTruthy();

    // Next feed read fails when authorization changes; server counts must be reprojected immediately.
    listInbox.mockRejectedValueOnce(new Error('network down'));
    await act(async () => {
      handlers?.onAuthorizationChanged?.();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('status')).toBeNull();
    expect(markSessionRead).not.toHaveBeenCalled();
    expect(inbox().unreadBySession).toEqual({ ses_a: 2 });
  });
});
