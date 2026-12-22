// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { InboxFeedResult, InboxSession, WorkbenchEventHandlers } from './ApiContext';
import { BotRosterContext } from './BotRosterContext';
import { NotificationPreferencesContext } from './NotificationPreferencesContext';
import { useWorkbenchInbox } from './WorkbenchInboxContext';
import { WorkbenchInboxProvider } from './WorkbenchInboxProvider';
import { DEFAULT_NOTIFICATION_PREFERENCES as preferences } from '../lib/notificationPreferences';

const apiRef = { current: null as unknown };
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

function inboxRow(
  sessionId: string,
  preview: string,
  lastActivityAt: string,
  unreadCount: number,
): InboxSession {
  return {
    session_id: sessionId,
    title: sessionId,
    scope_id: null,
    project_id: null,
    project_name: null,
    last_activity_at: lastActivityAt,
    last_message_author: 'agent',
    replied: false,
    preview_text: preview,
    preview_at: lastActivityAt,
    unread_count: unreadCount,
    unread: unreadCount > 0,
  };
}

const Probe = () => {
  const { inboxSessions, unreadBySession, totalUnread } = useWorkbenchInbox();
  return (
    <div>
      <div data-testid="total-unread">{totalUnread}</div>
      <ul>
        {inboxSessions.map((s) => (
          <li key={s.session_id} data-session-id={s.session_id}>
            {`${s.session_id}|${s.preview_text}|${unreadBySession[s.session_id] ?? 0}`}
          </li>
        ))}
      </ul>
    </div>
  );
};

const settle = () =>
  act(async () => {
    for (let i = 0; i < 15; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
  });

describe('WorkbenchInboxProvider revise-latest preview updates', () => {
  let handlers: WorkbenchEventHandlers | null = null;
  const initialRows = [
    inboxRow('ses_top', 'Newest other chat', '2026-12-22T12:00:00Z', 1),
    inboxRow('ses_bot_pm', 'Original Bot preview', '2026-12-22T11:00:00Z', 0),
    inboxRow('ses_older', 'Older chat', '2026-12-22T10:00:00Z', 2),
  ];

  beforeEach(() => {
    handlers = null;
    const listInbox = vi.fn(
      async (): Promise<InboxFeedResult> => ({
        sessions: initialRows,
        next_cursor: null,
        unread_by_session: { ses_top: 1, ses_older: 2 },
        unread_total: 3,
        unread_sessions: 2,
      }),
    );
    apiRef.current = {
      listInbox,
      markSessionRead: vi.fn(async () => ({ updated: 0 })),
      connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
        handlers = next;
        return () => undefined;
      },
    };
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('replaces preview words on inbox.session.updated for a rewrite or withdrawal without changing unread counts or reordering the list', async () => {
    render(
      <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(['ses_bot_pm']), known: true }, publish: () => {} }}>
        <NotificationPreferencesContext.Provider value={{ preferences, loaded: true, update: async () => true }}>
          <WorkbenchInboxProvider>
            <Probe />
          </WorkbenchInboxProvider>
        </NotificationPreferencesContext.Provider>
      </BotRosterContext.Provider>,
    );
    await settle();

    const snapshot = () => screen.getAllByRole('listitem').map((el) => el.textContent);
    expect(snapshot()).toEqual([
      'ses_top|Newest other chat|1',
      'ses_bot_pm|Original Bot preview|0',
      'ses_older|Older chat|2',
    ]);
    expect(screen.getByTestId('total-unread').textContent).toBe('3');

    // Rewrite publishes inbox.session.updated with new preview_text, same last_activity_at and same unread_count.
    act(() => {
      handlers?.onInboxSessionUpdated?.(
        inboxRow('ses_bot_pm', 'Rewritten Bot preview', '2026-12-22T11:00:00Z', 0),
      );
    });
    expect(snapshot()).toEqual([
      'ses_top|Newest other chat|1',
      'ses_bot_pm|Rewritten Bot preview|0',
      'ses_older|Older chat|2',
    ]);
    expect(screen.getByTestId('total-unread').textContent).toBe('3');

    // Withdrawal fallback to an earlier preview (or empty string when no earlier preview exists) also keeps order and unread count.
    act(() => {
      handlers?.onInboxSessionUpdated?.(
        inboxRow('ses_bot_pm', '', '2026-12-22T11:00:00Z', 0),
      );
    });
    expect(snapshot()).toEqual([
      'ses_top|Newest other chat|1',
      'ses_bot_pm||0',
      'ses_older|Older chat|2',
    ]);
    expect(screen.getByTestId('total-unread').textContent).toBe('3');
  });
});
