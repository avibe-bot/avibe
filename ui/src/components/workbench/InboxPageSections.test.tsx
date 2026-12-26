/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import type { InboxSession } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { BotRosterContext } from '../../context/BotRosterContext';
import { NotificationPreferencesContext } from '../../context/NotificationPreferencesContext';
import type { Bot } from '../../lib/bots';
import { writeInboxFilter } from '../../lib/inboxFilterMemory';
import { unreadByCategory, type NotificationPreferences } from '../../lib/notificationPreferences';
import { InboxPage } from './InboxPage';

const feed = vi.hoisted(() => ({
  inboxSessions: [] as InboxSession[],
  unreadBySession: {} as Record<string, number>,
  markRead: vi.fn(async () => true),
}));
vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    ...feed,
    totalUnread: Object.values(feed.unreadBySession).reduce((sum, n) => sum + n, 0),
    unreadSessions: Object.keys(feed.unreadBySession).length,
    unreadByCategory: unreadByCategory(feed.unreadBySession, new Set(['ses_cso'])),
    nextCursor: null,
    loading: false,
    loadingMore: false,
    refresh: vi.fn(),
    loadMore: vi.fn(),
  }),
}));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: true, can_read_instance: false } }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { mode?: string }) => (options?.mode ? `${key}:${options.mode}` : key),
  }),
}));
vi.mock('../ui/markdown', () => ({ Markdown: ({ content }: { content: string }) => <p>{content}</p> }));

const bots: Bot[] = [
  { handle: 'cso', display_name: 'CSO', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso', builtin: false, hide_details: true },
];
const botsState = {
  enabled: true,
  bots,
  botForSession: (id: string | null | undefined) => bots.find((bot) => bot.session_id === id),
  botForHandle: (handle: string | null | undefined) => bots.find((bot) => bot.handle === handle),
  displayName: (bot: Bot) => bot.display_name,
} as unknown as BotsState;

const row = (sessionId: string, title: string | null): InboxSession => ({
  session_id: sessionId, title, scope_id: null, project_id: 'proj_a', project_name: 'avibe',
  last_activity_at: '2026-11-01T12:00:00Z', last_message_author: 'agent',
  preview_text: `Reply in ${sessionId}`, preview_at: null, unread_count: 0, unread: false,
});

function mount(preferences: NotificationPreferences = { enabled: true, bots: true, sessions: true }) {
  render(
    <MemoryRouter initialEntries={['/inbox']}>
      <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(['ses_cso']), known: true }, publish: () => {} }}>
        <BotsContext.Provider value={botsState}>
          <NotificationPreferencesContext.Provider value={{ preferences, loaded: true, update: async () => true }}>
            <InboxPage onOpenSearch={() => {}} />
          </NotificationPreferencesContext.Provider>
        </BotsContext.Provider>
      </BotRosterContext.Provider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  writeInboxFilter('all', 0);
  feed.inboxSessions = [row('sesa1', 'Fix cache'), row('ses_cso', null), row('sesb2', 'Audit'), row('sesc3', 'Billing')];
  feed.unreadBySession = { ses_cso: 2, sesa1: 1, sesb2: 3 };
  feed.markRead.mockClear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

describe('Inbox page with Bots', () => {
  const cards = () => Array.from(document.querySelectorAll('[data-inbox-session-id]'));
  const card = (id: string) => document.querySelector<HTMLElement>(`[data-inbox-session-id="${id}"]`)!;

  it('files Bots and Sessions in one list, in the order of the feed, with no head and no tag', () => {
    mount();
    expect(cards().map((node) => node.getAttribute('data-inbox-session-id'))).toEqual(['sesa1', 'ses_cso', 'sesb2', 'sesc3']);
    expect(document.querySelector('section')).toBeNull();
    expect(card('ses_cso').textContent).toContain('CSO');
  });

  it("leads a topic's card with its partner's face, before the project and the title", () => {
    feed.inboxSessions = [
      { ...row('topic1', 'Pricing page'), partner: 'cso', agent_backend: 'vibey' },
      { ...row('sesb2', 'Audit'), agent_backend: 'codex' },
      row('sesc3', 'Billing'),
    ];
    mount();
    const head = (id: string) => card(id).firstElementChild!;
    expect(head('topic1').firstElementChild!.querySelector('.bot-avatar')).not.toBeNull();
    expect(head('topic1').textContent).toMatch(/avibe·Pricing page/);
    expect(head('sesb2').firstElementChild!.getAttribute('aria-hidden')).toBe('true');
    expect(head('sesb2').querySelector('.bot-avatar')).toBeNull();
    // An older server names nobody: no face rather than a wrong one.
    expect(head('sesc3').firstElementChild!.textContent).toBe('avibe');
  });

  it('marks everything read from the one button', () => {
    mount();
    fireEvent.click(screen.getByRole('button', { name: 'workbench.inbox.markAllRead' }));
    expect(feed.markRead.mock.calls.map(([id]) => id).sort()).toEqual(['ses_cso', 'sesa1', 'sesb2']);
  });

  it('shows the mode on its Notifications button, greys the muted kind on its cards, and opens the switches', () => {
    mount({ enabled: true, bots: true, sessions: false });

    expect(card('ses_cso').className).toContain('border-mint/45');
    expect(card('sesa1').className).not.toContain('border-mint/45');
    expect(card('sesa1').className).toContain('bg-foreground/[0.03]');

    const button = screen.getByRole('button', { name: /workbench.notifications.button/ });
    expect(button.textContent).toContain('workbench.notifications.mode.bots');
    fireEvent.click(button);
    expect(screen.getAllByRole('switch').map((node) => [node.getAttribute('aria-label'), node.getAttribute('aria-checked')])).toEqual([
      ['workbench.notifications.title', 'true'],
      ['workbench.notifications.bots', 'true'],
      ['workbench.notifications.sessions', 'false'],
    ]);
  });
});
