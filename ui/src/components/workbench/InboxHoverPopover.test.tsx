/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { Popover } from '../ui/popover';
import type { InboxSession } from '../../context/ApiContext';
import { readInboxFilter } from '../../lib/inboxFilterMemory';
import { InboxHoverPopover } from './WorkbenchSidebar';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { BotRosterContext } from '../../context/BotRosterContext';
import { NotificationPreferencesContext } from '../../context/NotificationPreferencesContext';
import type { Bot } from '../../lib/bots';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

// Each row renders its activity time relative to `Date.now()`, and the title is
// read out of the same button text, so the clock is pinned to the instant the
// fixture counts back from. Left on the wall clock, a week later the label turns
// into a calendar date and its digits run into the title.
const NOW = Date.UTC(2026, 8, 21, 12, 0);

// Newest first, the order the feed hands the popover.
const row = (id: number, minutesAgo: number): InboxSession => ({
  session_id: `session-${id}`, title: `Session ${id}`, scope_id: null,
  project_id: null, project_name: null,
  last_activity_at: new Date(NOW - minutesAgo * 60_000).toISOString(),
  last_message_author: 'agent', preview_text: `Preview ${id}`,
  preview_at: null, unread_count: 0, unread: false,
});

// `unreadSessions` counts the whole feed, so it is passed separately: the cases
// this popover has to get right are the ones where it exceeds what `sessions` holds.
function mount(
  sessions: InboxSession[],
  unreadBySession: Record<string, number>,
  unreadSessions = Object.keys(unreadBySession).length,
) {
  const peek = (
    <Popover open>
      <InboxHoverPopover
        sessions={sessions}
        unreadBySession={unreadBySession}
        unreadSessions={unreadSessions}
        totalUnread={Object.values(unreadBySession).reduce((sum, n) => sum + n, 0)}
        canMarkRead
        onItemClick={() => {}}
        onMarkAllRead={() => {}}
        onMouseEnter={() => {}}
        onMouseLeave={() => {}}
      />
    </Popover>
  );
  render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        {/* Stands in for the full Inbox page, so a link out of the peek is
            observable as the navigation it is meant to be. */}
        <Route path="/inbox" element={<p>Full inbox</p>} />
        <Route path="*" element={peek} />
      </Routes>
    </MemoryRouter>,
  );
  // Each row's link is the conversation's title (the row itself opens it).
  return screen
    .getAllByRole('link')
    .map((node) => node.textContent ?? '')
    .filter((text) => text.includes('Session '))
    .map((text) => text.match(/Session \d+/)?.[0] ?? '');
}

beforeEach(() => {
  vi.useFakeTimers({ now: NOW, toFake: ['Date'] });
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.useRealTimers();
});

it('shows the newest five in the order of the feed, whether read or not', () => {
  const sessions = [0, 1, 2, 3, 4, 5].map((id) => row(id, id * 10));
  expect(mount(sessions, { 'session-2': 1, 'session-3': 4 })).toEqual([
    'Session 0', 'Session 1', 'Session 2', 'Session 3', 'Session 4',
  ]);
  expect(screen.queryByText('workbench.inbox.moreUnreadInFull')).toBeNull();
});

it('says so when an unread session is older than the five', () => {
  const sessions = [0, 1, 2, 3, 4, 5].map((id) => row(id, id * 10));
  expect(mount(sessions, { 'session-5': 2 })).not.toContain('Session 5');
  expect(screen.getByRole('button', { name: 'workbench.inbox.moreUnreadInFull' })).toBeTruthy();
});

it('says so when an unread session sits outside the loaded pages', () => {
  // Five read rows loaded and three unread sessions counted feed-wide: two of the
  // three are older than the loaded window, so no ordering of these rows reaches
  // them and a header reading "3 unread" would otherwise sit above five read rows.
  const sessions = [0, 1, 2, 3, 4].map((id) => row(id, id * 10));
  mount(sessions, { 'session-4': 1 }, 3);
  const notice = screen.getByRole('button', { name: 'workbench.inbox.moreUnreadInFull' });
  fireEvent.click(notice);
  expect(screen.getByText('Full inbox')).toBeTruthy();
  // The full inbox resolves its tab from this store on entry, so the click has to
  // land the user on Unread rather than whichever tab they last left behind.
  expect(readInboxFilter()).toBe('unread');
});

it('stays quiet when the loaded rows already hold every unread session', () => {
  const sessions = [0, 1, 2].map((id) => row(id, id * 10));
  mount(sessions, { 'session-1': 1, 'session-2': 5 });
  expect(screen.queryByText('workbench.inbox.moreUnreadInFull')).toBeNull();
});

it('stays quiet when the peek is already full of unread sessions', () => {
  // Nothing is being hidden by the row limit that the header count does not
  // already state, so the notice would be noise on the common triage case.
  const sessions = [0, 1, 2, 3, 4, 5, 6].map((id) => row(id, id * 10));
  const unread = Object.fromEntries(sessions.map((s) => [s.session_id, 1]));
  expect(mount(sessions, unread)).toHaveLength(5);
  expect(screen.queryByText('workbench.inbox.moreUnreadInFull')).toBeNull();
});

describe('with Bots', () => {
  const bots: Bot[] = [
    { handle: 'main', display_name: 'Vibey', avatar: { kind: 'mascot' }, role: '', agent_name: 'main', session_id: 'ses_main', builtin: true, hide_details: true },
    { handle: 'cso', display_name: 'CSO', avatar: null, role: '', agent_name: 'cso', session_id: 'ses_cso', builtin: false, hide_details: true },
  ];
  const botsState = {
    enabled: true,
    bots,
    botForSession: (id: string | null | undefined) => bots.find((bot) => bot.session_id === id),
    botForHandle: (handle: string | null | undefined) => bots.find((bot) => bot.handle === handle),
    displayName: (bot: Bot) => bot.display_name,
  } as unknown as BotsState;
  const botRow = (sessionId: string, minutesAgo: number): InboxSession => ({ ...row(0, minutesAgo), session_id: sessionId, title: null });

  function mountWithBots(
    sessions: InboxSession[],
    unreadBySession: Record<string, number>,
    preferences = { enabled: true, bots: true, sessions: true },
  ) {
    const roster = { sessionIds: new Set(bots.map((bot) => bot.session_id)), known: true };
    render(
      <MemoryRouter initialEntries={['/']}>
        <BotRosterContext.Provider value={{ roster, publish: () => {} }}>
          <BotsContext.Provider value={botsState}>
            <NotificationPreferencesContext.Provider value={{ preferences, loaded: true, update: async () => true }}>
              <Popover open>
                <InboxHoverPopover
                  sessions={sessions}
                  unreadBySession={unreadBySession}
                  unreadSessions={Object.values(unreadBySession).filter((n) => n > 0).length}
                  totalUnread={Object.values(unreadBySession).reduce((sum, n) => sum + n, 0)}
                  canMarkRead
                  onItemClick={() => {}}
                  onMarkAllRead={() => {}}
                  onMouseEnter={() => {}}
                  onMouseLeave={() => {}}
                />
              </Popover>
            </NotificationPreferencesContext.Provider>
          </BotsContext.Provider>
        </BotRosterContext.Provider>
      </MemoryRouter>,
    );
  }
  const rowNames = () => screen
    .queryAllByRole('link')
    .map((node) => node.textContent ?? '')
    .map((text) => text.match(/Session \d+|Vibey|CSO/)?.[0])
    .filter(Boolean);

  const peekRow = (id: string) => document.querySelector<HTMLElement>(`[data-inbox-peek-id="${id}"]`)!;

  it('files Bots and Sessions in one list, the newest first, with no head over them', () => {
    const sessions = [botRow('ses_main', 1), row(1, 2), row(2, 3), botRow('ses_cso', 4), row(3, 5), row(4, 6)];
    mountWithBots(sessions, { ses_cso: 2, 'session-4': 1 });
    expect(rowNames()).toEqual(['Vibey', 'Session 1', 'Session 2', 'CSO', 'Session 3']);
    expect(document.querySelector('section')).toBeNull();
  });

  it('leads a row with the face of who answers there: a topic with its partner, a Session with its Agent', () => {
    mountWithBots([
      { ...row(1, 1), session_id: 'topic-1', partner: 'cso', agent_backend: 'vibey' },
      { ...row(2, 2), agent_backend: 'codex' },
      row(3, 3),
    ], {});
    const partner = peekRow('topic-1').firstElementChild!;
    expect(partner.getAttribute('aria-hidden')).toBe('true');
    expect(partner.querySelector('.bot-avatar')).not.toBeNull();
    // The project and the title stay as they were.
    expect(peekRow('topic-1').textContent).toContain('Session 1');
    expect(peekRow('session-2').firstElementChild!.querySelector('.bot-avatar')).toBeNull();
    expect(peekRow('session-2').children).toHaveLength(2);
    expect(peekRow('session-3').firstElementChild!.querySelector('.bot-avatar')).toBeNull();
    expect(peekRow('session-3').children).toHaveLength(2);
  });

  it('greys a muted kind count pill on each of its rows, and pictures the mode on the bell', () => {
    // The live Bot list and server-declared row category decide the kind; an id pattern does not.
    mountWithBots(
      [
        botRow('ses_cso', 1),
        { ...row(5, 2), session_id: 'top_cso_1', partner: 'cso', category: 'bot' },
        { ...row(7, 3), session_id: 'ses_ordinary', category: 'session' },
      ],
      { ses_cso: 1, top_cso_1: 2, ses_ordinary: 3 },
      { enabled: true, bots: true, sessions: false },
    );
    const csoPill = peekRow('ses_cso').querySelector('[data-unread-count]')!;
    const topicPill = peekRow('top_cso_1').querySelector('[data-unread-count]')!;
    const sesPill = peekRow('ses_ordinary').querySelector('[data-unread-count]')!;
    expect(csoPill.className).toContain('bg-mint');
    expect(topicPill.className).toContain('bg-mint');
    expect(sesPill.className).not.toContain('bg-mint');
    expect(sesPill.className).toContain('bg-foreground');
    expect(screen.getByRole('button', { name: 'workbench.notifications.open' }).textContent).toContain('workbench.notifications.mode.bots');
  });

  it('mutes a partner topic pill under Sessions only', () => {
    mountWithBots(
      [
        { ...row(5, 1), session_id: 'top_cso_1', partner: 'cso', category: 'bot' },
        { ...row(7, 2), session_id: 'ses_ordinary', category: 'session' },
      ],
      { top_cso_1: 2, ses_ordinary: 3 },
      { enabled: true, bots: false, sessions: true },
    );
    const topicPill = peekRow('top_cso_1').querySelector('[data-unread-count]')!;
    const sesPill = peekRow('ses_ordinary').querySelector('[data-unread-count]')!;
    expect(topicPill.className).not.toContain('bg-mint');
    expect(topicPill.className).toContain('bg-foreground');
    expect(sesPill.className).toContain('bg-mint');
  });

  it('swaps in the notification switches from the bell and back', () => {
    mountWithBots([botRow('ses_cso', 1), row(1, 2)], {});

    fireEvent.click(screen.getByRole('button', { name: 'workbench.notifications.open' }));
    expect(screen.getAllByRole('switch').map((node) => node.getAttribute('aria-label'))).toEqual([
      'workbench.notifications.title',
      'workbench.notifications.bots',
      'workbench.notifications.sessions',
    ]);
    expect(rowNames()).toEqual([]);

    fireEvent.click(screen.getByRole('button', { name: 'workbench.notifications.back' }));
    expect(rowNames()).toEqual(['CSO', 'Session 1']);
  });
});
