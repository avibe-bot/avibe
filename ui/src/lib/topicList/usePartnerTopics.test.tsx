/* @vitest-environment jsdom */

import { type ReactNode } from 'react';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import { ApiError, type ApiContextType } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import {
  WorkbenchInboxStoreContext,
  type WorkbenchInboxContextType,
  type WorkbenchInboxStore,
} from '@/context/WorkbenchInboxContext';
import type { WorkbenchEventHandlers } from '@/lib/apiClient/types';
import { TOPIC_LIST_DISABLED } from '@/lib/apiClient/domains/topicListApi';
import { EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { usePartnerTopics } from './usePartnerTopics';
import type { PartnerTopicsPageAnswer, TopicWireRow } from './wire';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function makeRow(
  id: string,
  partner: string,
  title: string,
  sortedAt: string,
  extra: Partial<TopicWireRow> = {},
): TopicWireRow {
  return {
    id,
    scope_id: null,
    project_id: null,
    title,
    agent_id: null,
    agent_name: null,
    agent_backend: null,
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    visibility: 'topic',
    partner,
    pinned: false,
    agent_status: 'idle',
    workdir: null,
    native_session_id: null,
    created_at: sortedAt,
    updated_at: sortedAt,
    last_active_at: sortedAt,
    metadata: {},
    sentence: { text: `Last words of ${title}`, message_id: `msg_${id}`, at: sortedAt },
    sorted_at: sortedAt,
    unread: 0,
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...extra,
  };
}

function createInboxStore(initial: { unreadBySession: Record<string, number>; unreadLoaded: boolean }) {
  let snapshot = {
    unreadBySession: initial.unreadBySession,
    unreadLoaded: initial.unreadLoaded,
  } as unknown as WorkbenchInboxContextType;
  const listeners = new Set<() => void>();
  const store: WorkbenchInboxStore = {
    getSnapshot: () => snapshot,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
  return {
    store,
    setUnread: (unreadBySession: Record<string, number>, unreadLoaded = true) => {
      snapshot = { unreadBySession, unreadLoaded } as unknown as WorkbenchInboxContextType;
      for (const listener of listeners) listener();
    },
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('usePartnerTopics', () => {
  it('pages newest visible words first (no pin promotion), preserves prior partner rows on revisit, and uses live Inbox unread counts', async () => {
    const t1 = makeRow('top2222222222', 'main', 'Newest', '2026-12-28T03:00:00Z', { unread: 1 });
    const t2 = makeRow('top3333333333', 'main', 'Middle pinned', '2026-12-28T02:00:00Z', { pinned: true, unread: 2 });
    const t3 = makeRow('top4444444444', 'main', 'Third', '2026-12-28T01:00:00Z');
    const t4 = makeRow('top5555555555', 'main', 'Older pinned', '2026-12-28T00:30:00Z', { pinned: true });
    const r1 = makeRow('top6666666666', 'research', 'Market brief', '2026-12-28T02:30:00Z');

    const readPartnerTopicsPage = vi.fn(
      async ({ partner, cursor }: { partner: string; cursor?: string | null; limit?: number }): Promise<PartnerTopicsPageAnswer> => {
        if (partner === 'main' && !cursor) return { rows: [t1, t2, t3], next: 'cur_page2', total: 4 };
        if (partner === 'main' && cursor === 'cur_page2') return { rows: [t4], next: null, total: 4 };
        if (partner === 'research') return { rows: [r1], next: null, total: 1 };
        return { rows: [], next: null };
      },
    );
    const connectWorkbenchEvents = vi.fn(() => () => undefined);
    const api = { readPartnerTopicsPage, connectWorkbenchEvents } as unknown as ApiContextType;
    const inbox = createInboxStore({ unreadBySession: {}, unreadLoaded: false });

    const wrapper = ({ children }: { children: ReactNode }) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <ApiContext.Provider value={api}>
          <WorkbenchInboxStoreContext.Provider value={inbox.store}>{children}</WorkbenchInboxStoreContext.Provider>
        </ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );

    const { result, rerender } = renderHook(({ handle }: { handle: string | null }) => usePartnerTopics(handle), {
      initialProps: { handle: 'main' as string | null },
      wrapper,
    });

    await waitFor(() => expect(result.current?.rows.map((r) => r.id)).toEqual(['top2222222222', 'top3333333333', 'top4444444444']));
    expect(result.current?.hasMore).toBe(true);
    // Before Inbox loads, falls back to wire row unread count.
    expect(result.current?.unreadOf('top2222222222')).toBe(1);
    expect(result.current?.unreadOf('top3333333333')).toBe(2);

    // Once Inbox loads, unreadOf tracks live Inbox counts even without sidebar TopicList activation.
    act(() => inbox.setUnread({ top2222222222: 5 }, true));
    expect(result.current?.unreadOf('top2222222222')).toBe(5);
    expect(result.current?.unreadOf('top3333333333')).toBe(0);

    // Load more appends page 2 in (sorted_at, id) order without promoting pinned rows.
    act(() => result.current?.onLoadMore());
    await waitFor(() => expect(result.current?.rows.map((r) => r.id)).toEqual([
      'top2222222222',
      'top3333333333',
      'top4444444444',
      'top5555555555',
    ]));
    expect(result.current?.hasMore).toBe(false);

    // Switch to another partner and back: event subscription stays connected (no churn) and
    // revisiting `main` keeps its 4 rows immediately while refreshing with limit=4.
    rerender({ handle: 'research' });
    await waitFor(() => expect(result.current?.rows.map((r) => r.id)).toEqual(['top6666666666']));
    expect(connectWorkbenchEvents).toHaveBeenCalledTimes(1);

    const revisit = deferred<PartnerTopicsPageAnswer>();
    readPartnerTopicsPage.mockImplementationOnce(() => revisit.promise);
    rerender({ handle: 'main' });
    // Kept rows show immediately without jumping to empty while refresh is in flight.
    expect(result.current?.rows.map((r) => r.id)).toEqual([
      'top2222222222',
      'top3333333333',
      'top4444444444',
      'top5555555555',
    ]);
    await waitFor(() => expect(readPartnerTopicsPage).toHaveBeenLastCalledWith({ partner: 'main', limit: 4 }));
    await act(async () => {
      revisit.resolve({ rows: [t1, t2, t3, t4], next: null, total: 4 });
    });
  });

  it('handles live events (rename, sentence/re-sort without pin promotion, drop + refill, and unheld topic bump)', async () => {
    const t1 = makeRow('top2222222222', 'main', 'Alpha', '2026-12-28T03:00:00Z', { pinned: true });
    const t2 = makeRow('top3333333333', 'main', 'Beta', '2026-12-28T02:00:00Z');
    const t3 = makeRow('top4444444444', 'main', 'Gamma', '2026-12-28T01:00:00Z');
    const t4 = makeRow('top5555555555', 'main', 'Delta', '2026-12-28T00:30:00Z');

    let handlers: WorkbenchEventHandlers | null = null;
    const readPartnerTopicsPage = vi
      .fn<() => Promise<PartnerTopicsPageAnswer>>()
      .mockResolvedValueOnce({ rows: [t1, t2, t3], next: 'cur_2', total: 4 })
      .mockResolvedValueOnce({ rows: [t2, t3, t4], next: null, total: 3 })
      .mockResolvedValueOnce({
        rows: [
          makeRow('top7777777777', 'main', 'Fresh from page 2', '2026-12-28T04:00:00Z'),
          t2,
          t3,
        ],
        next: 'cur_3',
        total: 4,
      });
    const api = {
      readPartnerTopicsPage,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => undefined;
      }),
    } as unknown as ApiContextType;

    const wrapper = ({ children }: { children: ReactNode }) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <ApiContext.Provider value={api}>{children}</ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );

    const { result } = renderHook(() => usePartnerTopics('main'), { wrapper });
    await waitFor(() => expect(result.current?.rows).toHaveLength(3));

    // 1. Live rename updates title in place with no network call.
    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'top3333333333',
        scope_id: null,
        event: 'updated',
        title: 'Beta renamed',
        project_id: null,
        partner: 'main',
      });
    });
    expect(result.current?.rows[1].title).toBe('Beta renamed');
    expect(readPartnerTopicsPage).toHaveBeenCalledTimes(1);

    // 2. Live inbox update bumps unpinned Beta above pinned Alpha (no pin promotion).
    act(() => {
      handlers?.onInboxSessionUpdated?.({
        session_id: 'top3333333333',
        project_id: null,
        partner: 'main',
        unread_count: 1,
        sorted_at: '2026-12-28T03:30:00Z',
        sentence: { text: 'New reply on Beta', message_id: 'msg_new', at: '2026-12-28T03:30:00Z' },
      } as never);
    });
    expect(result.current?.rows.map((r) => r.id)).toEqual(['top3333333333', 'top2222222222', 'top4444444444']);
    expect(result.current?.rows[0].sentence?.text).toBe('New reply on Beta');

    // 3. Archiving Alpha drops it immediately and refills from next page after settle delay.
    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'top2222222222',
        scope_id: null,
        event: 'archived',
        project_id: null,
        partner: 'main',
      });
    });
    expect(result.current?.rows.map((r) => r.id)).toEqual(['top3333333333', 'top4444444444']);
    await waitFor(() => expect(result.current?.rows.map((r) => r.id)).toEqual([
      'top3333333333',
      'top4444444444',
      'top5555555555',
    ]));

    // 4. An unheld topic of this partner speaking triggers a coalesced refresh.
    act(() => {
      handlers?.onInboxSessionUpdated?.({
        session_id: 'top7777777777',
        project_id: null,
        partner: 'main',
        unread_count: 1,
        sorted_at: '2026-12-28T04:00:00Z',
        sentence: { text: 'Spoke now', message_id: 'msg_7', at: '2026-12-28T04:00:00Z' },
      } as never);
    });
    await waitFor(() => expect(result.current?.rows[0]?.id).toBe('top7777777777'));
  });

  it('surfaces initial failure with retry, hides cleanly on 409 topic_list_disabled, and skips all calls when switch is off', async () => {
    const readPartnerTopicsPage = vi
      .fn<() => Promise<PartnerTopicsPageAnswer>>()
      .mockRejectedValueOnce(new Error('network down'))
      .mockResolvedValueOnce({
        rows: [makeRow('top2222222222', 'main', 'Recovered', '2026-12-28T03:00:00Z')],
        next: 'cur_2',
        total: 2,
      })
      .mockRejectedValueOnce(new ApiError('disabled', 409, TOPIC_LIST_DISABLED));
    const connectWorkbenchEvents = vi.fn(() => () => undefined);
    const api = { readPartnerTopicsPage, connectWorkbenchEvents } as unknown as ApiContextType;
    const onExperimentsChanged = vi.fn();
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);

    let topicList = false;
    const wrapper = ({ children }: { children: ReactNode }) => (
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList,
        }}
      >
        <ApiContext.Provider value={api}>{children}</ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );

    try {
      const { result, rerender } = renderHook(() => usePartnerTopics('main'), { wrapper });
      expect(result.current).toBeNull();
      expect(readPartnerTopicsPage).not.toHaveBeenCalled();
      expect(connectWorkbenchEvents).not.toHaveBeenCalled();

      // Switch turns on -> initial read fails -> error state exposed, retry recovers.
      topicList = true;
      rerender();
      await waitFor(() => expect(result.current?.error).toBe(true));
      expect(result.current?.rows).toEqual([]);

      act(() => result.current?.onRetry());
      await waitFor(() => expect(result.current?.rows.map((r) => r.id)).toEqual(['top2222222222']));
      expect(result.current?.error).toBe(false);

      // 409 topic_list_disabled during loadMore announces switch change and hides section cleanly.
      act(() => result.current?.onLoadMore());
      await waitFor(() => expect(result.current).toBeNull());
      expect(onExperimentsChanged).toHaveBeenCalledTimes(1);
    } finally {
      window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);
    }
  });
});
