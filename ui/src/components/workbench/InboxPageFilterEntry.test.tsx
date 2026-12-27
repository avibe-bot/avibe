/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import type { InboxSession } from '../../context/ApiContext';
import { readInboxFilter, writeInboxFilter } from '../../lib/inboxFilterMemory';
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

// Stands in for any caller that records the tab it wants and then navigates to
// /inbox — the sidebar peek's "unread is outside this preview" link does exactly
// this. Rendered beside the page so the navigation lands on the route the page
// is already mounted on, which is the case a fresh mount never exercises.
function ReEnter() {
  const navigate = useNavigate();
  return <button onClick={() => { writeInboxFilter('unread', 0); navigate('/inbox'); }}>Re-enter</button>;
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
  window.localStorage.clear();
});

it('honours a tab recorded just before navigating to the inbox it is already on', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-1': 1 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  writeInboxFilter('all', 0);
  mount();
  expect(visibleRows()).toBe(3);

  fireEvent.click(screen.getByText('Re-enter'));
  // Same route, so React Router keeps this page mounted and the mount-time
  // resolve never runs again. Re-entering still has to mean what entering means.
  expect(visibleRows()).toBe(1);
});

it('arriving with nothing unread opens on All and writes nothing to the remembered tab', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  writeInboxFilter('unread', 0);
  mount();
  expect(screen.getByRole('tab', { name: 'workbench.inbox.filterAll' }).getAttribute('aria-selected')).toBe('true');
  expect(visibleRows()).toBe(3);
  expect(readInboxFilter().tab).toBe('unread');
});

it('decides once counts arrive when entered before the first answer, without jumping after a user tap', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = false;
  feed.feedStatus = 'pending';
  writeInboxFilter('unread', 0);
  const view = render(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  // Before counts arrive, starts on Unread.
  expect(screen.getByRole('tab', { name: 'workbench.inbox.filterUnread' }).getAttribute('aria-selected')).toBe('true');

  // Counts land with 0 unread -> auto-opens All without writing to storage.
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  view.rerender(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  expect(screen.getByRole('tab', { name: 'workbench.inbox.filterAll' }).getAttribute('aria-selected')).toBe('true');
  expect(readInboxFilter().tab).toBe('unread');
  view.unmount();

  // If the user explicitly tapped Unread before counts landed, never jump away to All.
  feed.unreadLoaded = false;
  feed.feedStatus = 'pending';
  writeInboxFilter('unread', 0);
  const view2 = render(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole('tab', { name: 'workbench.inbox.filterUnread' }));
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  view2.rerender(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  expect(screen.getByRole('tab', { name: 'workbench.inbox.filterUnread' }).getAttribute('aria-selected')).toBe('true');
});

it('shows the loading skeleton instead of All caught up on a cold snapshot while counts are pending, and resolves on failed feed', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = {};
  feed.unreadLoaded = false;
  feed.feedStatus = 'pending';
  writeInboxFilter('unread', 0);
  const view = render(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  // Cached snapshot rows exist while counts are still pending: show skeleton, never flash "All caught up".
  expect(screen.getByRole('status').getAttribute('aria-busy')).toBe('true');
  expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();

  // If the feed fails before unreadLoaded arrives, stop awaiting and decide from what is there
  // so the skeleton never stands forever.
  feed.feedStatus = 'failed';
  view.rerender(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  expect(screen.queryByRole('status')).toBeNull();
  expect(screen.getByRole('tab', { name: 'workbench.inbox.filterAll' }).getAttribute('aria-selected')).toBe('true');
  expect(visibleRows()).toBe(3);
  view.unmount();

  // When nothing is cached and the feed fails, show the error alert (not an endless skeleton).
  feed.inboxSessions = [];
  feed.unreadLoaded = false;
  feed.feedStatus = 'failed';
  writeInboxFilter('unread', 0);
  render(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
  expect(screen.queryByRole('status')).toBeNull();
  expect(screen.getByRole('alert')).toBeTruthy();
});

it('supports arrow-key navigation and roving tabindex on the two-word tablist', () => {
  feed.inboxSessions = [0, 1, 2].map(row);
  feed.unreadBySession = { 'session-1': 1 };
  feed.unreadLoaded = true;
  feed.feedStatus = 'loaded';
  writeInboxFilter('unread', 0);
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
