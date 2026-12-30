/* @vitest-environment jsdom */
// A stranger's first letter has a row of its own in the owner's Inbox: counts (icon/tab/header),
// empty states, time ordering under 「未读」 (not 「全部」), hover popover (5 newest), Back scroll
// restoration, 「全部已读」 + 撤销 via `threads/seen`, non-owner omission, and inert plain text.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType, InboxFeedResult, InboxFirstLetter, InboxSession, WorkbenchEventHandlers } from '@/context/ApiContext';
import { BotRosterContext } from '@/context/BotRosterContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { NotificationPreferencesContext } from '@/context/NotificationPreferencesContext';
import { ToastProvider } from '@/context/ToastProvider';
import { WorkbenchInboxProvider } from '@/context/WorkbenchInboxProvider';
import { useWorkbenchInbox, type InboxState } from '@/context/WorkbenchInboxContext';
import type { Bot } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID } from '@/lib/mobileProjectsListMemory';
import { DEFAULT_NOTIFICATION_PREFERENCES } from '@/lib/notificationPreferences';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { Popover } from '@/components/ui/popover';

const seenThreadMock = vi.hoisted(() => vi.fn<(letterId: string) => Promise<void>>());
vi.mock('./letters/threadsApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./letters/threadsApi')>()),
  seenThread: (letterId: string) => seenThreadMock(letterId),
}));

import { InboxHoverPopover } from './InboxHoverPopover';
import { InboxPage } from './InboxPage';

const MAIN_BOT = {
  handle: 'main',
  display_name: '',
  avatar: { kind: 'mascot' },
  role: '',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: false,
  line: '',
  line_set_at: null,
} as unknown as Bot;

const PM_BOT = {
  handle: 'pm',
  display_name: '产品伙伴',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: '',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: false,
  line: '',
  line_set_at: null,
} as unknown as Bot;

const makeSession = (id: string, title: string, at: string, unread = 1): InboxSession => ({
  session_id: id,
  title,
  scope_id: null,
  project_id: null,
  project_name: null,
  last_activity_at: at,
  last_message_author: 'agent',
  preview_text: `Reply in ${title}`,
  preview_at: at,
  unread_count: unread,
  unread: unread > 0,
  summary: { text: `Reply in ${title}` },
});

const makeLetter = (overrides: Partial<InboxFirstLetter> = {}): InboxFirstLetter => ({
  id: 'row_1',
  letter: 'ltr_1',
  address: 'vibey@rk',
  partner: 'pm',
  name: '产品伙伴',
  at: '2026-12-30T00:00:00Z',
  rang_at: '2026-12-30T00:05:00Z',
  text: '你好，这是第一封信。',
  ...overrides,
});

function LocationSpy() {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <span data-testid="loc">{pathname + search}</span>
      <button type="button" data-testid="back" onClick={() => navigate(-1)}>Back</button>
    </div>
  );
}

let harnessKeySeq = 0;

function InboxProbe({
  feed,
  includePopover,
  onState,
}: {
  feed: boolean;
  includePopover: boolean;
  onState?: (state: InboxState) => void;
}) {
  const inbox = useWorkbenchInbox({ feed });
  onState?.(inbox);
  if (!includePopover) return null;
  return (
    <Popover open>
      <InboxHoverPopover
        sessions={inbox.inboxSessions}
        firstLetters={inbox.firstLetters}
        unreadBySession={inbox.unreadBySession}
        unreadSessions={inbox.unreadSessions}
        totalUnread={inbox.totalUnread}
        canMarkRead
        feedStatus={inbox.feedStatus}
        onItemClick={() => undefined}
        onMarkAllRead={inbox.markAllRead}
        onMouseEnter={() => undefined}
        onMouseLeave={() => undefined}
      />
    </Popover>
  );
}

function InboxHarness({
  listInbox,
  onHandlers,
  onState,
  includePopover = false,
  includePage = true,
  initialEntry = '/inbox',
  preferences = DEFAULT_NOTIFICATION_PREFERENCES,
}: {
  listInbox: (params?: unknown) => Promise<InboxFeedResult>;
  onHandlers?: (handlers: WorkbenchEventHandlers) => void;
  onState?: (state: InboxState) => void;
  includePopover?: boolean;
  includePage?: boolean;
  initialEntry?: string;
  preferences?: typeof DEFAULT_NOTIFICATION_PREFERENCES;
}) {
  const entryKey = `first-letter-test-${++harnessKeySeq}`;
  const api = {
    listInbox,
    markSessionRead: vi.fn(async () => ({ ok: true, updated: 1, unread_by_session: {} })),
    connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
      onHandlers?.(handlers);
      return () => undefined;
    }),
  } as unknown as ApiContextType;

  const bots: BotsState = {
    bots: [MAIN_BOT, PM_BOT],
    loaded: true,
    listed: true,
    rosterReadOrder: 1,
    limit: { count: 2, max: 10 },
    mainUnavailable: null,
    botForHandle: (h: string) => (h === 'main' ? MAIN_BOT : h === 'pm' ? PM_BOT : undefined),
    botForSession: (s: string) => (s === 'ses_main' ? MAIN_BOT : s === 'ses_pm' ? PM_BOT : undefined),
    displayName: (b: Bot) => b.display_name || i18n.t('bots.mainDefaultName'),
    holdOrder: () => () => {},
    refresh: vi.fn(async () => undefined),
  };

  return (
    <MemoryRouter initialEntries={[{ pathname: initialEntry, key: entryKey }]}>
      <ApiContext.Provider value={api}>
        <InstanceAuthorizationContext.Provider value={{ capabilities: OWNER_INSTANCE_CAPABILITIES, letters: true } as never}>
          <NotificationPreferencesContext.Provider value={{ preferences, loaded: true, update: vi.fn(async () => true) }}>
            <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(['ses_main', 'ses_pm']), known: true } } as never}>
              <BotsContext.Provider value={bots}>
                <ToastProvider>
                  <WorkbenchInboxProvider>
                    <InboxProbe feed={includePage || includePopover} includePopover={includePopover} onState={onState} />
                    <Routes>
                      <Route path="/inbox" element={includePage ? <InboxPage onOpenSearch={() => undefined} /> : null} />
                      <Route path="/contacts" element={<LocationSpy />} />
                      <Route path="*" element={<LocationSpy />} />
                    </Routes>
                  </WorkbenchInboxProvider>
                </ToastProvider>
              </BotsContext.Provider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </ApiContext.Provider>
    </MemoryRouter>
  );
}

describe('stranger first-letter row in Inbox', () => {
  beforeEach(async () => {
    seenThreadMock.mockReset().mockResolvedValue(undefined);
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('shows one letter when there is no unread chat (no empty state) and updates counts', async () => {
    let latest: InboxState | undefined;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [],
      next_cursor: null,
      unread_by_session: {},
      first_letters: [makeLetter({ partner: 'main', name: null })],
      unread_total: 1,
      unread_sessions: 1,
    }));

    render(<InboxHarness listInbox={listInbox} onState={(s) => { latest = s; }} />);
    await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_1"]')).not.toBeNull());

    // Uses the page's default name for main partner when `name` is null.
    expect(document.querySelector('[data-inbox-first-letter="ltr_1"]')?.textContent).toContain(
      `vibey@rk 第一次写信给${i18n.t('bots.mainDefaultName')}`,
    );
    expect(document.querySelector('[data-inbox-empty]')).toBeNull();
    expect(latest?.totalUnread).toBe(1);
    expect(latest?.unreadSessions).toBe(1);
    expect(latest?.badgeTotal).toBe(1);
  });

  it('orders a letter between unread chats by rang_at under 未读, hides it under 全部, and keeps stranger text inert', async () => {
    const newer = makeSession('ses_new', 'New Chat', '2026-12-30T00:10:00Z', 1);
    const older = makeSession('ses_old', 'Old Chat', '2026-12-30T00:01:00Z', 2);
    const letter = makeLetter({
      rang_at: '2026-12-30T00:05:00+00:00',
      text: '**bold** [evil](https://evil.example)\nline2\u202E',
    });
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [newer, older],
      next_cursor: null,
      unread_by_session: { ses_new: 1, ses_old: 2 },
      first_letters: [letter],
      unread_total: 4,
      unread_sessions: 3,
    }));

    render(<InboxHarness listInbox={listInbox} />);
    await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_1"]')).not.toBeNull());

    // Order under 未读: newer (00:10) -> first-letter (00:05) -> older (00:01).
    const flipIds = [...document.querySelectorAll<HTMLElement>('[data-flip-id]')].map((el) => el.dataset.flipId);
    expect(flipIds).toEqual(['ses_new', 'first-letter:row_1', 'ses_old']);

    // Inert one-line plain text: no nested link, no <strong>, bidi stripped.
    const row = document.querySelector('[data-inbox-first-letter="ltr_1"]')!;
    expect(row.querySelectorAll('a')).toHaveLength(1); // Only the card's own navigation link.
    expect(row.querySelector('strong')).toBeNull();
    expect(row.textContent).toContain('**bold** [evil](https://evil.example) line2');
    expect(row.textContent).not.toContain('\u202E');

    // Switch to 全部: letter row does NOT appear under 全部.
    fireEvent.click(document.querySelector('[data-inbox-filter="all"]')!);
    expect(document.querySelector('[data-inbox-first-letter="ltr_1"]')).toBeNull();
    expect(document.querySelectorAll('[data-inbox-session-id]')).toHaveLength(2);
  });

  it('opens the letter in Strangers Mail and restores scroll position on Back', async () => {
    const shell = document.createElement('div');
    shell.id = APP_SHELL_SCROLL_ID;
    shell.style.overflowY = 'auto';
    document.body.appendChild(shell);
    let scrollTopVal = 0;
    const rowHeight = 160;
    const maxScroll = () => Math.max(0, shell.querySelectorAll('article').length * rowHeight + 200 - 400);
    Object.defineProperties(shell, {
      scrollTop: {
        configurable: true,
        get: () => {
          scrollTopVal = Math.min(scrollTopVal, maxScroll());
          return scrollTopVal;
        },
        set: (next: number) => {
          scrollTopVal = Math.max(0, Math.min(next, maxScroll()));
        },
      },
      clientHeight: { configurable: true, value: 400 },
      scrollHeight: { configurable: true, get: () => maxScroll() + 400 },
    });
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const idx = Array.from(shell.querySelectorAll('article')).indexOf(this);
      const y = this === shell ? 0 : 100 + Math.max(0, idx) * rowHeight - shell.scrollTop;
      const height = this === shell ? 400 : rowHeight;
      return { x: 0, y, top: y, bottom: y + height, left: 0, right: 390, width: 390, height, toJSON: () => ({}) } as DOMRect;
    });

    const letter = makeLetter({ letter: 'ltr_open_me', rang_at: '2026-12-30T00:05:00Z' });
    let letterUnread = true;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: Array.from({ length: 6 }, (_, i) =>
        makeSession(`ses_${i}`, `Chat ${i}`, `2026-12-30T00:${String(10 - i).padStart(2, '0')}:00Z`, 1),
      ),
      next_cursor: null,
      unread_by_session: Object.fromEntries(Array.from({ length: 6 }, (_, i) => [`ses_${i}`, 1])),
      first_letters: letterUnread ? [letter] : [],
      unread_total: letterUnread ? 7 : 6,
      unread_sessions: letterUnread ? 7 : 6,
    }));

    try {
      render(<InboxHarness listInbox={listInbox} />, { container: shell });
      const row = await waitFor(() => {
        const el = shell.querySelector<HTMLElement>('[data-inbox-first-letter="ltr_open_me"]');
        if (!el) throw new Error('not mounted');
        return el;
      });
      shell.scrollTop = 240;
      fireEvent.click(row);
      expect((await screen.findByTestId('loc')).textContent).toBe('/contacts?view=mail&tab=strangers&open=ltr_open_me&from=inbox');

      // Seeing the letter removes its row; returning to /inbox still restores scroll position.
      letterUnread = false;
      fireEvent.click(screen.getByTestId('back'));
      await waitFor(() => expect(shell.querySelector('[data-inbox-session-id="ses_0"]')).not.toBeNull());
      await waitFor(() => expect(shell.scrollTop).toBeGreaterThan(0));
    } finally {
      rectSpy.mockRestore();
      shell.remove();
    }
  });

  it('includes first letters in 全部已读 with 6s 撤销, and commits via threads/seen', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let latest: InboxState | undefined;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeSession('ses_a', 'Chat A', '2026-12-30T00:10:00Z', 1)],
      next_cursor: null,
      unread_by_session: { ses_a: 1 },
      first_letters: [makeLetter({ letter: 'ltr_hold_1' })],
      unread_total: 2,
      unread_sessions: 2,
    }));

    render(<InboxHarness listInbox={listInbox} onState={(s) => { latest = s; }} />);
    await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_hold_1"]')).not.toBeNull());
    expect(latest?.totalUnread).toBe(2);

    // Click 全部已读 -> letter & chat vanish immediately, zero seen writes yet.
    fireEvent.click(document.querySelector('[data-inbox-markall]')!);
    await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_hold_1"]')).toBeNull());
    expect(latest?.totalUnread).toBe(0);
    expect(seenThreadMock).not.toHaveBeenCalled();

    // Click 撤销 -> letter & counts come right back, still zero seen writes!
    fireEvent.click(await screen.findByRole('button', { name: '撤销' }));
    await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_hold_1"]')).not.toBeNull());
    expect(latest?.totalUnread).toBe(2);
    expect(seenThreadMock).not.toHaveBeenCalled();

    // Click 全部已读 again and commit -> calls POST /api/mail/threads/seen { id: 'ltr_hold_1' }.
    fireEvent.click(document.querySelector('[data-inbox-markall]')!);
    await waitFor(() => expect(latest?.totalUnread).toBe(0));
    act(() => { latest?.commitMarkAllRead(); });
    await waitFor(() => expect(seenThreadMock).toHaveBeenCalledWith('ltr_hold_1'));
  });

  it('includes first letters in the app-icon badge from the first counts read and updates on mail.friends.updated', async () => {
    const setAppBadge = vi.fn(async () => undefined);
    const clearAppBadge = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'setAppBadge', { configurable: true, value: setAppBadge });
    Object.defineProperty(navigator, 'clearAppBadge', { configurable: true, value: clearAppBadge });

    let handlers: WorkbenchEventHandlers | undefined;
    let letters: InboxFirstLetter[] = [makeLetter({ letter: 'ltr_badge_1' })];
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [],
      next_cursor: null,
      unread_by_session: { ses_a: 2 },
      first_letters: letters,
      unread_total: 2 + letters.length,
      unread_sessions: 1 + letters.length,
    }));

    try {
      render(
        <InboxHarness
          listInbox={listInbox}
          includePage={false}
          onHandlers={(h) => { handlers = h; }}
        />,
      );
      await waitFor(() => expect(setAppBadge).toHaveBeenCalledWith(3));

      // Letter seen elsewhere -> mail.friends.updated refreshes counts -> badge drops to 2.
      letters = [];
      act(() => { handlers?.onFriendsUpdated?.(); });
      await waitFor(() => expect(setAppBadge).toHaveBeenLastCalledWith(2));
    } finally {
      Reflect.deleteProperty(navigator, 'setAppBadge');
      Reflect.deleteProperty(navigator, 'clearAppBadge');
    }
  });

  it('shows first letters in the 5-newest hover popover in time order', async () => {
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [
        makeSession('ses_1', 'Chat 1', '2026-12-30T00:10:00Z', 1),
        makeSession('ses_2', 'Chat 2', '2026-12-30T00:02:00Z', 1),
      ],
      next_cursor: null,
      unread_by_session: { ses_1: 1, ses_2: 1 },
      first_letters: [makeLetter({ letter: 'ltr_peek', rang_at: '2026-12-30T00:06:00Z' })],
      unread_total: 3,
      unread_sessions: 3,
    }));

    render(<InboxHarness listInbox={listInbox} includePage={false} includePopover />);
    await waitFor(() => expect(document.querySelector('[data-inbox-peek-letter="ltr_peek"]')).not.toBeNull());
    const peekIds = [...document.querySelectorAll<HTMLElement>('[data-flip-id]')].map((el) => el.dataset.flipId);
    expect(peekIds).toEqual(['ses_1', 'first-letter:row_1', 'ses_2']);
  });

  it('shows no first-letter rows when server omits first_letters (non-owner)', async () => {
    let latest: InboxState | undefined;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [makeSession('ses_a', 'Chat A', '2026-12-30T00:10:00Z', 1)],
      next_cursor: null,
      unread_by_session: { ses_a: 1 },
      unread_total: 1,
      unread_sessions: 1,
    }));

    render(<InboxHarness listInbox={listInbox} onState={(s) => { latest = s; }} />);
    await waitFor(() => expect(document.querySelector('[data-inbox-session-id="ses_a"]')).not.toBeNull());
    expect(document.querySelector('[data-inbox-first-letter]')).toBeNull();
    expect(latest?.firstLetters).toEqual([]);
    expect(latest?.totalUnread).toBe(1);
    expect(latest?.badgeTotal).toBe(1);
  });

  it('obeys the Sessions notification switch for outside badges while keeping the in-app row and count', async () => {
    const setAppBadge = vi.fn(async () => undefined);
    const clearAppBadge = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'setAppBadge', { configurable: true, value: setAppBadge });
    Object.defineProperty(navigator, 'clearAppBadge', { configurable: true, value: clearAppBadge });

    let latest: InboxState | undefined;
    const listInbox = vi.fn(async (): Promise<InboxFeedResult> => ({
      sessions: [],
      next_cursor: null,
      unread_by_session: {},
      first_letters: [makeLetter({ letter: 'ltr_muted_badge' })],
      unread_total: 1,
      unread_sessions: 1,
    }));

    try {
      render(
        <InboxHarness
          listInbox={listInbox}
          preferences={{ ...DEFAULT_NOTIFICATION_PREFERENCES, sessions: false }}
          onState={(s) => { latest = s; }}
        />,
      );
      await waitFor(() => expect(document.querySelector('[data-inbox-first-letter="ltr_muted_badge"]')).not.toBeNull());
      await waitFor(() => expect(clearAppBadge).toHaveBeenCalled());
      expect(setAppBadge).not.toHaveBeenCalled();
      expect(latest?.badgeTotal).toBe(0);
      expect(latest?.totalUnread).toBe(1);
      expect(latest?.unreadSessions).toBe(1);
    } finally {
      Reflect.deleteProperty(navigator, 'setAppBadge');
      Reflect.deleteProperty(navigator, 'clearAppBadge');
    }
  });
});
