/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import type { InboxSession } from '../../context/ApiContext';
import { keepInboxTab } from '../../lib/inboxFilterMemory';
import { InboxPage } from './InboxPage';

const feed = vi.hoisted(() => ({
  inboxSessions: [] as InboxSession[],
  unreadBySession: {} as Record<string, number>,
  unreadLoaded: true as boolean | undefined,
  feedStatus: 'loaded' as 'pending' | 'loaded' | 'failed',
  loading: false,
  nextCursor: null as string | null,
  refresh: vi.fn(),
  loadMore: vi.fn(),
  markRead: vi.fn(),
  markAllRead: vi.fn(),
  commitMarkAllRead: vi.fn(),
}));
vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    ...feed,
    totalUnread: Object.values(feed.unreadBySession).reduce((sum, n) => sum + n, 0),
    unreadSessions: Object.keys(feed.unreadBySession).length,
    loadingMore: false,
  }),
}));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: true, can_read_instance: false } }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../ui/markdown', () => ({ Markdown: ({ content }: { content: string }) => <p>{content}</p> }));

const row = (id: number): InboxSession => ({
  session_id: `session-${id}`, title: `Session ${id}`, scope_id: null,
  project_id: null, project_name: null, last_activity_at: '2026-09-21T12:00:00Z',
  last_message_author: 'agent', preview_text: `Reply ${id}`,
  preview_at: null, unread_count: 0, unread: false,
});

// Stands in for the sidebar's ways to the Inbox. Rendered beside the page so the navigation lands on
// the route the page is already mounted on, which is the case a fresh mount never exercises.
function ReEnter() {
  const navigate = useNavigate();
  return <button onClick={() => navigate('/inbox')}>Re-enter</button>;
}

const visibleRows = () => document.querySelectorAll('[data-inbox-session-id]').length;

function mount() {
  render(
    <MemoryRouter initialEntries={['/inbox']}>
      <Routes>
        <Route path="/inbox" element={<><InboxPage onOpenSearch={() => {}} /><ReEnter /></>} />
      </Routes>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  keepInboxTab('default', 'unread');
  window.localStorage.clear();
});

it('opens Unread for whoever comes to the inbox it is already on', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-1': 1 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  keepInboxTab('default', 'all');
  mount();
  expect(visibleRows()).toBe(3);

  fireEvent.click(screen.getByText('Re-enter'));
  // Same route, so React Router keeps this page mounted. Re-entering still has to mean what
  // entering means.
  expect(visibleRows()).toBe(1);
});

const tab = (name: string) => screen.getByRole('tab', { name: new RegExp(`workbench.inbox.${name}`) }).getAttribute('aria-selected');
const page = () => (
  <MemoryRouter initialEntries={['/inbox']}>
    <InboxPage onOpenSearch={() => {}} />
  </MemoryRouter>
);

it('opens Unread on a first visit and stays there with nothing unread', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  mount();
  expect(tab('filterUnread')).toBe('true');
  expect(screen.getByText('workbench.inbox.allClearTitle')).toBeTruthy();

  // Entering again is no reason either.
  fireEvent.click(screen.getByText('Re-enter'));
  expect(tab('filterUnread')).toBe('true');
});

it('stays on Unread when the last unread conversation is read', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-1': 1 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  const view = render(page());
  expect(visibleRows()).toBe(1);
  feed.unreadBySession = {};
  view.rerender(page());
  expect(tab('filterUnread')).toBe('true');
  expect(screen.getByText('workbench.inbox.allClearTitle')).toBeTruthy();
});

it.each(['unread', 'all'] as const)('keeps a chosen %s after hours in the background', (chosen) => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  const selected = chosen === 'all' ? 'filterAll' : 'filterUnread';
  render(page());
  fireEvent.click(screen.getByRole('tab', { name: new RegExp(`workbench.inbox.${selected}`) }));
  expect(tab(selected)).toBe('true');

  const visibility = vi.spyOn(document, 'visibilityState', 'get');
  const now = vi.spyOn(Date, 'now');
  visibility.mockReturnValue('hidden');
  fireEvent(document, new Event('visibilitychange'));
  now.mockReturnValue(new Date().getTime() + 5 * 3_600_000);
  visibility.mockReturnValue('visible');
  fireEvent(document, new Event('visibilitychange'));
  expect(tab(selected)).toBe('true');
  now.mockRestore();
  visibility.mockRestore();
});

it('does not move while the counts load: neither with nothing unread nor when they cannot be read', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = false;
  feed.feedStatus = 'pending';
  const view = render(page());
  // Rows from the device's snapshot stand here before the counts: a skeleton, never "All caught up" as a guess.
  expect(tab('filterUnread')).toBe('true');
  expect(screen.getByRole('status').getAttribute('aria-busy')).toBe('true');
  expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();

  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  view.rerender(page());
  expect(tab('filterUnread')).toBe('true');
  expect(screen.getByText('workbench.inbox.allClearTitle')).toBeTruthy();
  view.unmount();

  // The read failed: it says so with a retry, in the tab he is in, and claims nothing about what is unread.
  feed.unreadLoaded = false;
  feed.feedStatus = 'failed';
  render(page());
  expect(screen.queryByRole('status')).toBeNull();
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();
  expect(tab('filterUnread')).toBe('true');
  // The other tab still shows what is there.
  fireEvent.click(screen.getByRole('tab', { name: /workbench.inbox.filterAll/ }));
  expect(visibleRows()).toBe(3);
  expect(tab('filterAll')).toBe('true');
});

it('never says all caught up beside an unread count whose conversation is not here yet', () => {
  // A phone opened on another page: the counts are read there, the rows are still the device's snapshot.
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-99': 2 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'pending';
  const view = render(page());
  expect(screen.getByRole('tab', { name: /filterUnread/ }).textContent).toContain('1');
  expect(screen.getByRole('status').getAttribute('aria-busy')).toBe('true');
  expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();

  feed.feedStatus = 'failed';
  view.rerender(page());
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();

  feed.inboxSessions = [99, 0, 1, 2].map(row);
  feed.feedStatus = 'loaded';
  view.rerender(page());
  expect(visibleRows()).toBe(1);
});

it('supports arrow-key navigation and roving tabindex on the two-word tablist', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-1': 1 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  keepInboxTab('default', 'unread');
  mount();
  const unreadTab = screen.getByRole('tab', { name: /workbench.inbox.filterUnread/ });
  const allTab = screen.getByRole('tab', { name: 'workbench.inbox.filterAll' });
  expect(unreadTab.tabIndex).toBe(0);
  expect(allTab.tabIndex).toBe(-1);

  unreadTab.focus();
  fireEvent.keyDown(unreadTab, { key: 'ArrowRight' });
  expect(allTab.getAttribute('aria-selected')).toBe('true');
  expect(allTab.tabIndex).toBe(0);
  expect(unreadTab.tabIndex).toBe(-1);
  expect(document.activeElement).toBe(allTab);

  fireEvent.keyDown(allTab, { key: 'ArrowLeft' });
  expect(unreadTab.getAttribute('aria-selected')).toBe('true');
  expect(document.activeElement).toBe(unreadTab);
});

describe('the tab belongs to the visit', () => {
  function Elsewhere() {
    const navigate = useNavigate();
    return <>
      <button onClick={() => navigate('/chat/b')}>Another chat</button>
      <button onClick={() => navigate('/projects')}>Workbench</button>
      <button onClick={() => navigate('/inbox')}>Inbox</button>
      <button onClick={() => navigate(-1)}>Back</button>
    </>;
  }
  const press = (name: string) => fireEvent.click(screen.getByText(name));
  const start = () => {
    feed.inboxSessions = [0, 1, 2].map(row);
    feed.unreadBySession = { 'session-1': 1 };
    feed.unreadLoaded = true;
    feed.feedStatus = 'loaded';
    render(
      <MemoryRouter initialEntries={['/projects']}>
        <Routes>
          <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
          <Route path="*" element={null} />
        </Routes>
        <Elsewhere />
      </MemoryRouter>,
    );
    press('Inbox');
    expect(tab('filterUnread')).toBe('true');
    fireEvent.click(screen.getByRole('tab', { name: 'workbench.inbox.filterAll' }));
  };

  it('is kept on the way back from a conversation, also over a second one', () => {
    start();
    fireEvent.click(document.querySelector('[data-inbox-session-id="session-2"]')!);
    press('Another chat');
    press('Back');
    press('Back');
    expect(tab('filterAll')).toBe('true');
  });

  it('is Unread again for whoever comes from another page, and nothing is left in the browser', () => {
    start();
    press('Workbench');
    press('Inbox');
    expect(tab('filterUnread')).toBe('true');
    expect(window.localStorage.length).toBe(0);
  });
});
