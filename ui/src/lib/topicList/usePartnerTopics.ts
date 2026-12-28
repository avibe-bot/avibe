import { useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { useApi } from '@/context/ApiContext';
import { WorkbenchInboxStoreContext } from '@/context/WorkbenchInboxContext';
import { TOPIC_LIST_DISABLED } from '@/lib/apiClient/domains/topicListApi';
import { announceExperimentsChanged } from '@/lib/experimentsChanged';
import { sessionActivityInboxAction } from '@/lib/inboxActivity';
import { isPartnerTopicId } from '@/lib/partnerTopicId';

import { applyTopicRowAnswer, compareTimes } from './state';
import type { TopicRowData } from './types';
import { useTopicListEnabled } from './useTopicListEnabled';
import { useTopicUnread } from './useTopicUnread';
import type { TopicWireRow } from './wire';

export const PARTNER_TOPICS_PAGE_SIZE = 3;
const MAX_REFRESH_LIMIT = 200;
const REFRESH_SETTLE_MS = 250;

const NOT_LISTENING = () => () => undefined;

const isPageHidden = (): boolean =>
  typeof document !== 'undefined' && document.visibilityState === 'hidden';

const isTopicListDisabledError = (error: unknown): boolean =>
  (error as { code?: unknown } | null)?.code === TOPIC_LIST_DISABLED;

/** Newest visible words first, breaking ties by id descending. Pins belong to places, not a partner's card. */
export function comparePartnerTopicRows(
  left: Pick<TopicRowData, 'sorted_at' | 'id'>,
  right: Pick<TopicRowData, 'sorted_at' | 'id'>,
): number {
  const byTime = compareTimes(right.sorted_at, left.sorted_at);
  if (byTime !== 0) return byTime;
  if (left.id === right.id) return 0;
  return left.id < right.id ? 1 : -1;
}

export interface PartnerTopicsState {
  rows: readonly TopicRowData[];
  /** Unread messages of one topic, as the list counts them. */
  unreadOf: (id: string) => number;
  hasMore: boolean;
  loadingMore: boolean;
  error: boolean;
  onLoadMore: () => void;
  onRetry: () => void;
}

type PartnerTopicsEntry = {
  rows: TopicWireRow[];
  next: string | null;
  loaded: boolean;
  loadingMore: boolean;
  error: boolean;
};

const EMPTY_ENTRY: PartnerTopicsEntry = {
  rows: [],
  next: null,
  loaded: false,
  loadingMore: false,
  error: false,
};

function mergePartnerRows(existing: readonly TopicWireRow[], incoming: readonly TopicWireRow[]): TopicWireRow[] {
  const byId = new Map<string, TopicWireRow>();
  for (const row of existing) byId.set(row.id, row);
  for (const row of incoming) {
    const held = byId.get(row.id);
    if (!held || compareTimes(row.sorted_at, held.sorted_at) > 0) {
      byId.set(row.id, row);
    }
  }
  return [...byId.values()].sort(comparePartnerTopicRows);
}

/**
 * One partner's open readable topics for its Contacts card, paginated in place (`limit=3`, newest
 * visible words first, no pin promotion) and kept current by the workbench event stream the topic
 * list already uses. Keeps each visited partner's last answer while the page lives so switching
 * back does not jump, and returns `null` when the topic list switch is off.
 */
export function usePartnerTopics(handle: string | null): PartnerTopicsState | null {
  const api = useApi();
  const topicsEnabled = useTopicListEnabled();
  const topicUnread = useTopicUnread();
  const inbox = useContext(WorkbenchInboxStoreContext);
  const unreadBySession = useSyncExternalStore(
    inbox && topicsEnabled ? inbox.subscribe : NOT_LISTENING,
    () => (topicsEnabled ? (inbox?.getSnapshot().unreadBySession ?? null) : null),
  );
  const unreadLoaded = useSyncExternalStore(
    inbox && topicsEnabled ? inbox.subscribe : NOT_LISTENING,
    () => topicsEnabled && inbox?.getSnapshot().unreadLoaded === true,
  );

  const [entries, setEntries] = useState<Record<string, PartnerTopicsEntry>>({});
  const [refused, setRefused] = useState(false);

  const mountedRef = useRef(true);
  const entriesRef = useRef(entries);
  const activeHandleRef = useRef<string | null>(topicsEnabled && !refused ? handle : null);
  const genByHandleRef = useRef<Map<string, number>>(new Map());
  const loadingMoreRef = useRef<Set<string>>(new Set());
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const dirtyWhenHiddenRef = useRef(false);

  const activeHandle = topicsEnabled && !refused ? handle : null;

  useEffect(() => {
    entriesRef.current = entries;
  }, [entries]);

  useEffect(() => {
    activeHandleRef.current = activeHandle;
  }, [activeHandle]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (refreshTimerRef.current !== null) {
        clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = null;
      }
    };
  }, []);

  // When the topic-list switch goes off, discard kept rows and any prior 409 refusal asynchronously
  // so turning it back on later starts fresh.
  useEffect(() => {
    if (topicsEnabled) return undefined;
    let cancelled = false;
    genByHandleRef.current.clear();
    loadingMoreRef.current.clear();
    dirtyWhenHiddenRef.current = false;
    if (refreshTimerRef.current !== null) {
      clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = null;
    }
    queueMicrotask(() => {
      if (cancelled || !mountedRef.current) return;
      setRefused(false);
      setEntries((prev) => (Object.keys(prev).length === 0 ? prev : {}));
    });
    return () => {
      cancelled = true;
    };
  }, [topicsEnabled]);

  const handleDisabled = useCallback(() => {
    genByHandleRef.current.clear();
    loadingMoreRef.current.clear();
    dirtyWhenHiddenRef.current = false;
    if (refreshTimerRef.current !== null) {
      clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = null;
    }
    announceExperimentsChanged();
    if (!mountedRef.current) return;
    setRefused(true);
    setEntries({});
  }, []);

  const readPage = useCallback(
    async (target: string, options?: { preserveWindow?: boolean; clearError?: boolean }) => {
      if (!target || !topicsEnabled) return;
      const existing = entriesRef.current[target];
      const limit =
        options?.preserveWindow && existing && existing.rows.length > PARTNER_TOPICS_PAGE_SIZE
          ? Math.min(existing.rows.length, MAX_REFRESH_LIMIT)
          : PARTNER_TOPICS_PAGE_SIZE;
      const gen = (genByHandleRef.current.get(target) ?? 0) + 1;
      genByHandleRef.current.set(target, gen);
      loadingMoreRef.current.delete(target);

      if (options?.clearError) {
        setEntries((prev) => {
          const cur = prev[target];
          if (!cur || !cur.error) return prev;
          return { ...prev, [target]: { ...cur, error: false } };
        });
      }

      try {
        const answer = await api.readPartnerTopicsPage({ partner: target, limit });
        if (!mountedRef.current || genByHandleRef.current.get(target) !== gen) return;
        const rows = [...answer.rows].sort(comparePartnerTopicRows);
        setEntries((prev) => ({
          ...prev,
          [target]: {
            rows,
            next: answer.next,
            loaded: true,
            loadingMore: false,
            error: false,
          },
        }));
      } catch (error) {
        if (!mountedRef.current || genByHandleRef.current.get(target) !== gen) return;
        if (isTopicListDisabledError(error)) {
          handleDisabled();
          return;
        }
        setEntries((prev) => {
          const cur = prev[target] ?? EMPTY_ENTRY;
          // Keep rows that are already shown; surface error cleanly when none are loaded.
          return {
            ...prev,
            [target]: {
              ...cur,
              loadingMore: false,
              error: true,
            },
          };
        });
      }
    },
    [api, handleDisabled, topicsEnabled],
  );

  const scheduleRefresh = useCallback(
    (target: string) => {
      if (!target || target !== activeHandleRef.current) return;
      if (isPageHidden()) {
        dirtyWhenHiddenRef.current = true;
        return;
      }
      if (refreshTimerRef.current !== null) return;
      refreshTimerRef.current = setTimeout(() => {
        refreshTimerRef.current = null;
        const current = activeHandleRef.current;
        if (!mountedRef.current || !current) return;
        if (isPageHidden()) {
          dirtyWhenHiddenRef.current = true;
          return;
        }
        void readPage(current, { preserveWindow: true });
      }, REFRESH_SETTLE_MS);
    },
    [readPage],
  );

  // Initial read when a partner opens, and quiet window-preserving refresh on revisit.
  useEffect(() => {
    if (!activeHandle) return undefined;
    if (refreshTimerRef.current !== null) {
      clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = null;
    }
    if (isPageHidden()) {
      dirtyWhenHiddenRef.current = true;
      return undefined;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled || !mountedRef.current) return;
      void readPage(activeHandle, { preserveWindow: true });
    });
    return () => {
      cancelled = true;
    };
  }, [activeHandle, readPage]);

  // Keep cached and active partner topics current via the workbench event stream.
  const shouldSubscribe = Boolean(activeHandle);
  useEffect(() => {
    if (!shouldSubscribe) return undefined;

    const patchHeldRow = (
      sessionId: string,
      updater: (row: TopicWireRow) => TopicWireRow,
      options?: { resort?: boolean },
    ): void => {
      setEntries((prev) => {
        let nextEntries: Record<string, PartnerTopicsEntry> | null = null;
        for (const [key, entry] of Object.entries(prev)) {
          const index = entry.rows.findIndex((row) => row.id === sessionId);
          if (index === -1) continue;
          const current = entry.rows[index];
          const updated = updater(current);
          if (updated === current) continue;
          const rows = entry.rows.slice();
          rows[index] = updated;
          if (options?.resort) rows.sort(comparePartnerTopicRows);
          nextEntries ??= { ...prev };
          nextEntries[key] = { ...entry, rows };
        }
        return nextEntries ?? prev;
      });
    };

    const dropHeldRow = (sessionId: string): { droppedFromActive: boolean; needsRefill: boolean } => {
      let droppedFromActive = false;
      let needsRefill = false;
      const current = activeHandleRef.current;
      const prevEntries = entriesRef.current;
      for (const [key, entry] of Object.entries(prevEntries)) {
        if (!entry.rows.some((row) => row.id === sessionId)) continue;
        if (key === current) {
          droppedFromActive = true;
          needsRefill = entry.next !== null && entry.rows.length - 1 < PARTNER_TOPICS_PAGE_SIZE;
        }
      }
      setEntries((prev) => {
        let nextEntries: Record<string, PartnerTopicsEntry> | null = null;
        for (const [key, entry] of Object.entries(prev)) {
          if (!entry.rows.some((row) => row.id === sessionId)) continue;
          nextEntries ??= { ...prev };
          nextEntries[key] = {
            ...entry,
            rows: entry.rows.filter((row) => row.id !== sessionId),
          };
        }
        return nextEntries ?? prev;
      });
      return { droppedFromActive, needsRefill };
    };

    const isHeldInActive = (sessionId: string): boolean => {
      const current = activeHandleRef.current;
      if (!current) return false;
      return entriesRef.current[current]?.rows.some((row) => row.id === sessionId) ?? false;
    };

    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        const current = activeHandleRef.current;
        if (current) scheduleRefresh(current);
      },
      onProjectsChanged: () => {
        const current = activeHandleRef.current;
        if (current) scheduleRefresh(current);
      },
      onAuthorizationChanged: () => {
        const current = activeHandleRef.current;
        if (current) scheduleRefresh(current);
      },
      onBotsChanged: ({ handle: changed }) => {
        const current = activeHandleRef.current;
        if (current && (!changed || changed === current)) scheduleRefresh(current);
      },
      onSessionActivity: (data) => {
        const id = data.session_id;
        const current = activeHandleRef.current;
        const listed = 'project_id' in data;

        if (data.event === 'moved') {
          if (!listed) {
            const { needsRefill } = dropHeldRow(id);
            if (needsRefill && current) scheduleRefresh(current);
            return;
          }
          if (current && data.partner === current && !isHeldInActive(id)) {
            scheduleRefresh(current);
          }
          return;
        }

        if (sessionActivityInboxAction(data) === 'drop') {
          const { needsRefill } = dropHeldRow(id);
          if (needsRefill && current) scheduleRefresh(current);
          return;
        }

        if (data.event === 'updated') {
          if (Object.prototype.hasOwnProperty.call(data, 'title')) {
            patchHeldRow(id, (row) => (row.title === (data.title ?? null) ? row : { ...row, title: data.title ?? null }));
          }
          return;
        }

        if (data.event === 'created' || data.event === 'restored') {
          if (!current) return;
          if (data.partner === current || (data.partner === undefined && isPartnerTopicId(id))) {
            scheduleRefresh(current);
          }
          return;
        }

        if (!listed || data.sorted_at === undefined) return;
        const held = isHeldInActive(id);
        patchHeldRow(
          id,
          (row) => applyTopicRowAnswer(row, { sentence: data.sentence, sortedAt: data.sorted_at }),
          { resort: true },
        );
        if (!held && current && data.partner === current) {
          scheduleRefresh(current);
        }
      },
      onInboxSessionUpdated: (row) => {
        if (row.sorted_at === undefined) return;
        const id = row.session_id;
        const current = activeHandleRef.current;
        const held = isHeldInActive(id);
        patchHeldRow(
          id,
          (existing) => applyTopicRowAnswer(existing, { sentence: row.sentence, sortedAt: row.sorted_at }),
          { resort: true },
        );
        if (!held && current && row.partner === current) {
          scheduleRefresh(current);
        }
      },
    });

    const onVisibilityChange = () => {
      if (isPageHidden()) return;
      const current = activeHandleRef.current;
      if (!current) return;
      if (dirtyWhenHiddenRef.current || !entriesRef.current[current]?.loaded) {
        dirtyWhenHiddenRef.current = false;
        void readPage(current, { preserveWindow: true });
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, readPage, scheduleRefresh, shouldSubscribe]);

  const onLoadMore = useCallback(() => {
    const target = activeHandleRef.current;
    if (!target || loadingMoreRef.current.has(target)) return;
    const entry = entriesRef.current[target];
    if (!entry || !entry.next || entry.loadingMore) return;

    const cursor = entry.next;
    const mineGen = genByHandleRef.current.get(target) ?? 0;
    loadingMoreRef.current.add(target);
    setEntries((prev) => {
      const cur = prev[target];
      if (!cur || cur.loadingMore) return prev;
      return { ...prev, [target]: { ...cur, loadingMore: true } };
    });

    void (async () => {
      try {
        const answer = await api.readPartnerTopicsPage({
          partner: target,
          cursor,
          limit: PARTNER_TOPICS_PAGE_SIZE,
        });
        loadingMoreRef.current.delete(target);
        if (!mountedRef.current || (genByHandleRef.current.get(target) ?? 0) !== mineGen) return;
        setEntries((prev) => {
          const cur = prev[target];
          if (!cur) return prev;
          return {
            ...prev,
            [target]: {
              ...cur,
              rows: mergePartnerRows(cur.rows, answer.rows),
              next: answer.next,
              loaded: true,
              loadingMore: false,
              error: false,
            },
          };
        });
      } catch (error) {
        loadingMoreRef.current.delete(target);
        if (!mountedRef.current || (genByHandleRef.current.get(target) ?? 0) !== mineGen) return;
        if (isTopicListDisabledError(error)) {
          handleDisabled();
          return;
        }
        setEntries((prev) => {
          const cur = prev[target];
          if (!cur) return prev;
          return { ...prev, [target]: { ...cur, loadingMore: false } };
        });
      }
    })();
  }, [api, handleDisabled]);

  const onRetry = useCallback(() => {
    const target = activeHandleRef.current;
    if (!target) return;
    void readPage(target, { clearError: true });
  }, [readPage]);

  const activeEntry = activeHandle ? (entries[activeHandle] ?? EMPTY_ENTRY) : null;
  const activeRows = activeEntry?.rows;

  const wireUnreadById = useMemo(() => {
    const map = new Map<string, number>();
    if (!activeRows) return map;
    for (const row of activeRows) {
      if (row.unread > 0) map.set(row.id, row.unread);
    }
    return map;
  }, [activeRows]);

  const unreadOf = useCallback(
    (id: string): number => {
      if (inbox && unreadLoaded) return unreadBySession?.[id] ?? 0;
      const fromList = topicUnread.of(id);
      if (fromList > 0) return fromList;
      return wireUnreadById.get(id) ?? 0;
    },
    [inbox, topicUnread, unreadBySession, unreadLoaded, wireUnreadById],
  );

  return useMemo(() => {
    if (!activeHandle || !activeEntry) return null;
    return {
      rows: activeEntry.rows,
      unreadOf,
      hasMore: activeEntry.next !== null,
      loadingMore: activeEntry.loadingMore,
      error: activeEntry.error,
      onLoadMore,
      onRetry,
    };
  }, [activeEntry, activeHandle, onLoadMore, onRetry, unreadOf]);
}
