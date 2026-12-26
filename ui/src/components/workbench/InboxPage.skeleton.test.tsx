/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { InboxSession } from '../../context/ApiContext';
import type { InboxFeedStatus } from '../../context/WorkbenchInboxContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { writeInboxFilter } from '../../lib/inboxFilterMemory';
import { HANDOVER_CLASS } from '../ui/skeleton-handover';
import { InboxPage } from './InboxPage';

// The Inbox loads behind skeleton cards, never a spinner or an empty state it then
// takes back (ui/design: inbox/inbox-page/loading). Known rows (the local snapshot)
// show at once; the refresh icon spins only for a refresh the reader asked for.

const feed = vi.hoisted(() => ({
  inboxSessions: [] as InboxSession[],
  unreadBySession: {} as Record<string, number>,
  loading: true,
  feedStatus: 'pending' as InboxFeedStatus,
  refresh: vi.fn(),
}));
vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    ...feed,
    totalUnread: Object.values(feed.unreadBySession).reduce((sum, n) => sum + n, 0),
    unreadSessions: Object.keys(feed.unreadBySession).length,
    nextCursor: null,
    loadingMore: false,
    loadMore: vi.fn(),
    markRead: vi.fn(),
    markAllRead: vi.fn(),
    commitMarkAllRead: vi.fn(),
  }),
}));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: true, can_read_instance: false } }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../ui/markdown', () => ({ Markdown: ({ content }: { content: string }) => <p>{content}</p> }));

const row = (id: string): InboxSession => ({
  session_id: id, title: id, scope_id: null, project_id: 'proj_a', project_name: 'avibe',
  last_activity_at: '2026-11-01T12:00:00Z', last_message_author: 'agent',
  summary: { text: `Reply in ${id}` },
  preview_text: `Reply in ${id}`, preview_at: null, unread_count: 1, unread: true,
});

const app = (bots = false) => (
  <MemoryRouter initialEntries={['/inbox']}>
    <BotsContext.Provider value={{ enabled: bots, bots: [], botForSession: () => undefined, displayName: () => '' } as unknown as BotsState}>
      <InboxPage onOpenSearch={() => {}} />
    </BotsContext.Provider>
  </MemoryRouter>
);
const cardsSkeleton = () => screen.queryAllByRole('status').filter((node) => node.querySelector(':scope > .skeleton-shimmer'));
const spinning = () => document.querySelectorAll('.animate-spin');

beforeEach(() => {
  writeInboxFilter('unread', 0);
  feed.inboxSessions = [];
  feed.unreadBySession = {};
  feed.loading = true;
  feed.feedStatus = 'pending';
  feed.refresh = vi.fn();
});
afterEach(cleanup);

describe('the Inbox first load', () => {
  it('shows 8 topic-row skeletons in one panel, not an empty state, a zero count, or a spinner', () => {
    render(app());
    const skeletons = cardsSkeleton();
    expect(skeletons).toHaveLength(1);
    expect(skeletons[0].querySelectorAll('.min-h-\\[3\\.375rem\\]')).toHaveLength(8);
    expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();
    expect(screen.queryByText('workbench.inbox.headerCount')).toBeNull();
    expect(spinning()).toHaveLength(0);
  });

  it('shows known rows at once, with no skeleton, while the live read is out', () => {
    feed.inboxSessions = [row('ses_a')];
    feed.unreadBySession = { ses_a: 1 };
    render(app());
    expect(screen.getByText('Reply in ses_a')).toBeTruthy();
    expect(cardsSkeleton()).toHaveLength(0);
    const list = document.querySelector('[data-inbox-session-id="ses_a"]')!.closest('[data-flip-id]')!.parentElement!;
    expect(list.className).toContain('flex-col');
    expect(list.className).not.toContain('starting:opacity-0');
  });

  it('fades the first page in where the skeleton was', () => {
    const view = render(app());
    feed.inboxSessions = [row('ses_a')];
    feed.unreadBySession = { ses_a: 1 };
    feed.loading = false;
    feed.feedStatus = 'loaded';
    view.rerender(app());
    expect(cardsSkeleton()).toHaveLength(0);
    const list = document.querySelector('[data-inbox-session-id="ses_a"]')!.closest('[data-flip-id]')!.parentElement!;
    expect(list.className).toContain(HANDOVER_CLASS);
  });

  it('says a failed first read failed and offers a retry, not a skeleton or an all-clear', () => {
    feed.loading = false;
    feed.feedStatus = 'failed';
    feed.refresh = vi.fn(() => Promise.resolve());
    render(app());
    expect(cardsSkeleton()).toHaveLength(0);
    expect(screen.queryAllByRole('status')).toHaveLength(0);
    expect(screen.queryByText('workbench.inbox.allClearTitle')).toBeNull();
    expect(screen.queryByText('workbench.inbox.headerCount')).toBeNull();
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toContain('workbench.inbox.loadError');
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(feed.refresh).toHaveBeenCalledTimes(1);
  });

  it('with Bots, draws the same one panel of 8 face-led skeleton rows and no head', () => {
    render(app(true));
    const region = cardsSkeleton()[0];
    expect(region.querySelector('section')).toBeNull();
    expect(region.querySelectorAll('.size-6.rounded-full')).toHaveLength(8);
  });

  it('matches the real 54px two-line row box in the skeleton', () => {
    const view = render(app());
    const skeletonRow = cardsSkeleton()[0].querySelector<HTMLElement>('.min-h-\\[3\\.375rem\\]')!;
    expect(skeletonRow.className).toContain('px-3');
    expect(skeletonRow.className).toContain('py-2');
    expect(skeletonRow.className).toContain('gap-2.5');
    view.unmount();
    feed.inboxSessions = [row('ses_a')];
    feed.unreadBySession = { ses_a: 1 };
    feed.loading = false;
    feed.feedStatus = 'loaded';
    render(app());
    const realRow = document.querySelector<HTMLElement>('[data-inbox-session-id="ses_a"]')!;
    for (const token of ['min-h-[3.375rem]', 'px-3', 'py-2', 'gap-2.5']) {
      expect(realRow.className).toContain(token);
    }
  });
});
