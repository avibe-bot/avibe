/** @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '../../context/BotsContext';
import { WorkbenchInboxStoreContext, type WorkbenchInboxTrackedStore } from '../../context/WorkbenchInboxContext';
import type { Bot } from '../../lib/bots';

const prefetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/chatPrefetch', () => ({
  CHAT_PREFETCH_CANDIDATES: 5,
  maxPrefetchCandidatesForOrigin: () => 5,
  prefetchChatSnapshots: prefetch,
}));

import { useChatPrefetch } from './useChatPrefetch';

// The hook offers what the Inbox surface already shows, plus visible partners/Bots
// and unread conversations, once that surface is active and its feed read has
// answered, with the main Bot's conversation pinned and the chat on screen named.

const Probe = ({ rows, ready }: { rows: Array<{ session_id: string; last_activity_at?: string }>; ready: boolean }) => {
  useChatPrefetch(rows, ready);
  return null;
};

const mainBot = { handle: 'main', session_id: 'ses_main', builtin: true } as Bot;
const helperBot = { handle: 'helper', session_id: 'ses_helper', builtin: false } as Bot;

const withProviders = (
  state: Partial<BotsState> | null,
  path: string,
  child: React.ReactNode,
  unreadBySession?: Record<string, number>,
) => {
  let node: React.ReactNode = <MemoryRouter initialEntries={[path]}>{child}</MemoryRouter>;
  if (state) node = <BotsContext.Provider value={state as BotsState}>{node}</BotsContext.Provider>;
  if (unreadBySession) {
    const store = {
      getSnapshot: () => ({ unreadBySession }),
      subscribe: () => () => undefined,
    } as unknown as WorkbenchInboxTrackedStore;
    node = <WorkbenchInboxStoreContext.Provider value={store}>{node}</WorkbenchInboxStoreContext.Provider>;
  }
  return node;
};

const rows = (count: number) =>
  Array.from({ length: count }, (_, i) => ({
    session_id: `ses_${i}`,
    last_activity_at: `2026-12-31T0${count - i}:00:00Z`,
  }));

const expectedCandidates = (count: number, slice = 5) =>
  rows(count).slice(0, slice).map((row) => ({ sessionId: row.session_id, lastActivityAt: row.last_activity_at }));

afterEach(() => {
  cleanup();
  prefetch.mockReset();
});

describe('useChatPrefetch', () => {
  it('offers up to the origin cap of Inbox Sessions once the surface is ready', () => {
    const feed = rows(8);
    const view = render(withProviders(null, '/inbox', <Probe rows={feed} ready={false} />));
    expect(prefetch).not.toHaveBeenCalled();

    view.rerender(withProviders(null, '/inbox', <Probe rows={feed} ready />));
    expect(prefetch).toHaveBeenCalledTimes(1);
    expect(prefetch).toHaveBeenCalledWith(expectedCandidates(8), { pinned: null, open: null });

    // A new feed with the same leading rows offers nothing new.
    view.rerender(withProviders(null, '/inbox', <Probe rows={[...feed.slice(0, 5), { session_id: 'ses_new_tail' }]} ready />));
    expect(prefetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    { path: '/inbox', open: null },
    { path: '/chat/ses_main', open: 'ses_main' },
    { path: '/chat/ses_3', open: 'ses_3' },
  ])('pins the main Bot conversation on $path and names the chat on screen', ({ path, open }) => {
    render(withProviders({ mainBot, bots: [mainBot, helperBot] }, path, <Probe rows={rows(8)} ready />));
    expect(prefetch).toHaveBeenCalledWith(expectedCandidates(8), {
      pinned: 'ses_main',
      open,
      bots: ['ses_helper'],
    });
  });

  it('offers the main Bot conversation even when the feed is empty', () => {
    render(withProviders({ mainBot, bots: [mainBot] }, '/inbox', <Probe rows={[]} ready />));
    expect(prefetch).toHaveBeenCalledWith([], { pinned: 'ses_main', open: null });
  });

  it('does not pin the main Bot conversation when the roster reports it unavailable', () => {
    render(withProviders({ mainBot, mainBotUnavailable: 'main_session_invalid', bots: [mainBot] }, '/inbox', <Probe rows={rows(8)} ready />));
    expect(prefetch).toHaveBeenCalledWith(expectedCandidates(8), {
      pinned: null,
      open: null,
      bots: ['ses_main'],
    });
  });

  it('includes unread conversations from the Inbox store not yet in the loaded page', () => {
    const feed = rows(2);
    render(
      withProviders(
        null,
        '/inbox',
        <Probe rows={feed} ready />,
        { ses_0: 1, ses_unread_deep: 3, ses_read: 0 },
      ),
    );
    expect(prefetch).toHaveBeenCalledWith(
      [
        ...expectedCandidates(2, 2),
        { sessionId: 'ses_unread_deep', lastActivityAt: null },
      ],
      { pinned: null, open: null },
    );
  });
});
