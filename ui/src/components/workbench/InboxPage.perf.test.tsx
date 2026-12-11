/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { InboxSession } from '../../context/ApiContext';
import { writeInboxFilter } from '../../lib/inboxFilterMemory';
import { InboxPage } from './InboxPage';

const counters = vi.hoisted(() => ({
  relativeTimeCalls: 0,
  sectionHeaderRenders: 0,
  pendingRequestsRenders: 0,
  refreshResolvers: [] as Array<() => void>,
}));

vi.mock('../../lib/relativeTime', () => ({
  formatRelativeTime: (iso: string) => {
    counters.relativeTimeCalls += 1;
    return iso;
  },
}));

vi.mock('./InboxSectionHeader', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./InboxSectionHeader')>();
  return {
    ...actual,
    InboxSectionHeader: (props: Parameters<typeof actual.InboxSectionHeader>[0]) => {
      counters.sectionHeaderRenders += 1;
      return actual.InboxSectionHeader(props);
    },
  };
});

vi.mock('../ui/vault-pending-requests', () => ({
  VaultPendingRequests: () => {
    counters.pendingRequestsRenders += 1;
    return null;
  },
}));

const feed = vi.hoisted(() => ({
  inboxSessions: [] as InboxSession[],
  unreadBySession: {} as Record<string, number>,
  actions: {
    refresh: () =>
      new Promise<void>((resolve) => {
        counters.refreshResolvers.push(resolve);
      }),
    loadMore: () => Promise.resolve(),
    markRead: () => Promise.resolve(true),
  },
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    inboxSessions: feed.inboxSessions,
    unreadBySession: feed.unreadBySession,
    ...feed.actions,
    totalUnread: Object.values(feed.unreadBySession).reduce((a, b) => a + b, 0),
    unreadSessions: Object.keys(feed.unreadBySession).length,
    unreadByCategory: { bot: 1, session: 149 },
    nextCursor: 'cursor_next',
    feedStatus: 'loaded',
    loading: false,
    loadingMore: false,
  }),
}));

const bots = vi.hoisted(() => {
  const mainBot = { id: 'main', name: 'main', display_name: 'Main Bot', avatar: null, session_id: 'bot-0' };
  return {
    enabled: true,
    botForSession: (id: string) => (id === 'bot-0' ? mainBot : undefined),
    displayName: () => 'Main Bot',
  };
});
vi.mock('../../context/BotsContext', () => ({ useBots: () => bots }));

const roster = vi.hoisted(() => ({ roster: { sessionIds: new Set(['bot-0']) } }));
vi.mock('../../context/BotRosterContext', () => ({ useBotRoster: () => roster }));

const prefs = vi.hoisted(() => ({ preferences: { enabled: true, categories: { bot: 'loud', session: 'loud' } } }));
vi.mock('../../context/NotificationPreferencesContext', () => ({ useNotificationPreferences: () => prefs }));

const authorization = vi.hoisted(() => ({ capabilities: { can_chat: true, can_read_instance: false } }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({ useInstanceAuthorization: () => authorization }));

const pendingVault = vi.hoisted(() => ({
  requests: [] as never[],
  refresh: () => undefined,
  forget: () => undefined,
}));
vi.mock('../../context/PendingVaultRequestsContext', () => ({
  usePendingVaultRequestsList: () => pendingVault,
}));

const pendingDevices = vi.hoisted(() => ({
  requests: [] as never[],
  currentDeviceId: null,
  refresh: () => undefined,
}));
vi.mock('../../context/PendingDeviceRequestsContext', () => ({
  usePendingDeviceRequestsList: () => pendingDevices,
  livePendingDeviceRequests: () => [],
}));

const i18n = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock('react-i18next', () => ({ useTranslation: () => i18n }));
vi.mock('../ui/markdown', () => ({ Markdown: ({ content }: { content: string }) => <p>{content}</p> }));
vi.mock('./NotificationMenu', () => ({ NotificationMenu: () => <div data-testid="notif-menu">menu</div> }));

const makeSession = (id: string, index: number): InboxSession => ({
  session_id: id,
  title: `Session ${index}`,
  scope_id: null,
  project_id: 'proj_a',
  project_name: 'avibe',
  last_activity_at: new Date(Date.UTC(2026, 10, 6, 8, 0, 0) - index * 60_000).toISOString(),
  last_message_author: 'agent',
  replied: false,
  preview_text: `Preview ${index}`,
  preview_at: null,
  unread_count: 1,
  unread: true,
});

const renderPage = () => (
  <MemoryRouter initialEntries={['/inbox']}>
    <InboxPage onOpenSearch={() => {}} />
  </MemoryRouter>
);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'], now: Date.UTC(2026, 10, 6, 8, 0, 0) });
  writeInboxFilter('all', 0);
  const sessions: InboxSession[] = [makeSession('bot-0', 0)];
  const unread: Record<string, number> = { 'bot-0': 1 };
  for (let i = 1; i < 150; i += 1) {
    const id = `ses-${i}`;
    sessions.push(makeSession(id, i));
    unread[id] = 1;
  }
  feed.inboxSessions = sessions;
  feed.unreadBySession = unread;
  counters.relativeTimeCalls = 0;
  counters.sectionHeaderRenders = 0;
  counters.pendingRequestsRenders = 0;
  counters.refreshResolvers = [];
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('InboxPage scale & render isolation', () => {
  it('isolates notifications popover and refresh state from 150 inbox rows and updates O(1) cards on SSE upsert', async () => {
    const view = render(renderPage());
    expect(counters.relativeTimeCalls).toBe(150);
    expect(counters.sectionHeaderRenders).toBe(2);
    expect(counters.pendingRequestsRenders).toBe(1);

    // 1. Opening and closing notifications popover must not re-render any InboxCard or section.
    counters.relativeTimeCalls = 0;
    counters.sectionHeaderRenders = 0;
    counters.pendingRequestsRenders = 0;

    const notifButton = screen.getByRole('button', { name: 'workbench.notifications.button' });
    fireEvent.click(notifButton);
    expect(screen.getByTestId('notif-menu')).toBeTruthy();
    fireEvent.click(notifButton);

    expect(counters.relativeTimeCalls).toBe(0);
    expect(counters.sectionHeaderRenders).toBe(0);
    expect(counters.pendingRequestsRenders).toBe(0);

    // 2. Refresh button toggling refreshing state must not re-render memoized feed sections or cards.
    const refreshButtons = screen.getAllByRole('button', { name: 'workbench.inbox.refresh' });
    fireEvent.click(refreshButtons[0]);
    await act(async () => {
      for (const resolve of counters.refreshResolvers.splice(0)) resolve();
    });
    expect(counters.relativeTimeCalls).toBe(0);
    expect(counters.sectionHeaderRenders).toBe(0);
    expect(counters.pendingRequestsRenders).toBe(0);

    // 3. Updating 1 of 150 sessions re-renders only that 1 card, not the other 149.
    const updated = [...feed.inboxSessions];
    updated[50] = { ...updated[50], preview_text: 'Fresh agent reply', unread_count: 2 };
    feed.inboxSessions = updated;
    feed.unreadBySession = { ...feed.unreadBySession, 'ses-50': 2 };

    view.rerender(renderPage());
    expect(counters.relativeTimeCalls).toBe(1);
    expect(counters.pendingRequestsRenders).toBe(0);
  });
});
