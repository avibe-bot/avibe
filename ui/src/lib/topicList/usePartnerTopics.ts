import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { useApi } from '@/context/ApiContext';
import { WorkbenchInboxStoreContext } from '@/context/WorkbenchInboxContext';
import { TOPIC_LIST_DISABLED } from '@/lib/apiClient/domains/topicListApi';
import { announceExperimentsChanged } from '@/lib/experimentsChanged';
import { invalidateInFlightGets } from '@/lib/inFlightGets';
import { sessionActivityInboxAction } from '@/lib/inboxActivity';
import { isPartnerTopicId } from '@/lib/partnerTopicId';

import { applyTopicRowAnswer, compareTimes } from './state';
import type { TopicRowData, TopicSentence } from './types';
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

/** Evict matching `/api/topic-list/page?partner=...` entries from `apiFetch`'s single-flight GET
 *  map so event-triggered refreshes, retries, and auth-change reads cannot coalesce onto a slower
 *  pre-event request. */
function evictPartnerPageGets(target?: string): void {
  if (target === undefined) {
    invalidateInFlightGets((path) => path.startsWith('/api/topic-list/page?partner='));
    return;
  }
  const prefix = `/api/topic-list/page?${new URLSearchParams({ partner: target })}`;
  invalidateInFlightGets((path) => path === prefix || path.startsWith(`${prefix}&`));
}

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
  /** True while an explicit retry after an initial load failure is in flight. */
  retrying?: boolean;
  onLoadMore: () => void;
  onRetry: () => void;
}

type PartnerTopicsEntry = {
  rows: TopicWireRow[];
  next: string | null;
  loaded: boolean;
  loadingMore: boolean;
  error: boolean;
  retrying: boolean;
};

const EMPTY_ENTRY: PartnerTopicsEntry = {
  rows: [],
  next: null,
  loaded: false,
  loadingMore: false,
  error: false,
  retrying: false,
};

type LiveOp =
  | { seq: number; kind: 'drop'; id: string }
  | { seq: number; kind: 'rename'; id: string; title: string | null }
  | { seq: number; kind: 'answer'; id: string; sentence?: TopicSentence | null; sortedAt?: string };

/** Replay live events that landed while a read was in flight onto that read's answer rows. */
function applyLiveOps(rows: readonly TopicWireRow[], ops: readonly LiveOp[], afterSeq: number): TopicWireRow[] {
  let next = [...rows];
  for (const op of ops) {
    if (op.seq <= afterSeq) continue;
    if (op.kind === 'drop') {
      next = next.filter((row) => row.id !== op.id);
    } else if (op.kind === 'rename') {
      next = next.map((row) => (row.id === op.id ? { ...row, title: op.title } : row));
    } else {
      next = next.map((row) =>
        row.id === op.id ? applyTopicRowAnswer(row, { sentence: op.sentence, sortedAt: op.sortedAt }) : row,
      );
    }
  }
  return next.sort(comparePartnerTopicRows);
}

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
  // Monotonic generation counter + fence: never reset to 0 so an old in-flight answer can never
  // match a newly allocated generation after an invalidation (auth change or switch toggle).
  const nextGenRef = useRef(0);
  const minValidGenRef = useRef(0);
  const genByHandleRef = useRef<Map<string, number>>(new Map());
  const inFlightPageGenRef = useRef<Map<string, number>>(new Map());
  const loadingMoreGenRef = useRef<Map<string, number>>(new Map());
  // Sequence clock & overlay buffer for live events that arrive while a read is in flight.
  const seqRef = useRef(0);
  const inFlightCountRef = useRef(0);
  const liveOpsRef = useRef<LiveOp[]>([]);
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const dirtyWhenHiddenRef = useRef(false);

  const activeHandle = topicsEnabled && !refused ? handle : null;

  // Sync render mirrors in layout effects so clicks arriving immediately after DOM commit
  // (before passive effects flush) never read stale `entriesRef` / `activeHandleRef`.
  useLayoutEffect(() => {
    entriesRef.current = entries;
  }, [entries]);

  useLayoutEffect(() => {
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

  const invalidateAll = useCallback(() => {
    const fence = ++nextGenRef.current;
    minValidGenRef.current = fence;
    genByHandleRef.current.clear();
    inFlightPageGenRef.current.clear();
    loadingMoreGenRef.current.clear();
    liveOpsRef.current = [];
    dirtyWhenHiddenRef.current = false;
    evictPartnerPageGets();
    if (refreshTimerRef.current !== null) {
      clearTimeout(refreshTimerRef.current);
      refreshTimerRef.current = null;
    }
  }, []);

  const isGenCurrent = useCallback((target: string, gen: number): boolean => (
    mountedRef.current && gen > minValidGenRef.current && genByHandleRef.current.get(target) === gen
  ), []);

  // When the topic-list switch goes off, invalidate in-flight reads and discard kept rows/refusal
  // asynchronously so turning it back on later starts fresh.
  useEffect(() => {
    if (topicsEnabled) return undefined;
    let cancelled = false;
    invalidateAll();
    queueMicrotask(() => {
      if (cancelled || !mountedRef.current) return;
      setRefused(false);
      setEntries((prev) => (Object.keys(prev).length === 0 ? prev : {}));
    });
    return () => {
      cancelled = true;
    };
  }, [invalidateAll, topicsEnabled]);

  const handleDisabled = useCallback(() => {
    invalidateAll();
    announceExperimentsChanged();
    if (!mountedRef.current) return;
    setRefused(true);
    setEntries({});
  }, [invalidateAll]);

  const scheduleRefreshRef = useRef<(target: string) => void>(() => undefined);

  const readPage = useCallback(
    async (target: string, options?: { preserveWindow?: boolean; retry?: boolean; fresh?: boolean }) => {
      if (!target || !topicsEnabled) return;
      if (options?.fresh) evictPartnerPageGets(target);
      const existing = entriesRef.current[target];
      const wasLoadingMore = loadingMoreGenRef.current.has(target);
      const baseLen =
        options?.preserveWindow && existing
          ? Math.max(existing.rows.length, PARTNER_TOPICS_PAGE_SIZE)
          : PARTNER_TOPICS_PAGE_SIZE;
      const wanted = wasLoadingMore ? baseLen + PARTNER_TOPICS_PAGE_SIZE : baseLen;
      const limit = Math.min(wanted, MAX_REFRESH_LIMIT);

      const gen = ++nextGenRef.current;
      genByHandleRef.current.set(target, gen);
      inFlightPageGenRef.current.set(target, gen);
      loadingMoreGenRef.current.delete(target);

      const readSeq = ++seqRef.current;
      inFlightCountRef.current += 1;

      if (options?.retry) {
        setEntries((prev) => {
          const cur = prev[target] ?? EMPTY_ENTRY;
          if (cur.retrying) return prev;
          return { ...prev, [target]: { ...cur, retrying: true } };
        });
      }

      try {
        const answer = await api.readPartnerTopicsPage({ partner: target, limit });
        if (!isGenCurrent(target, gen)) return;
        const rows = applyLiveOps(answer.rows, liveOpsRef.current, readSeq);
        const droppedDuringRead = rows.length < answer.rows.length;
        setEntries((prev) => ({
          ...prev,
          [target]: {
            rows,
            next: answer.next,
            loaded: true,
            loadingMore: false,
            error: false,
            retrying: false,
          },
        }));
        if (droppedDuringRead && answer.next !== null && rows.length < PARTNER_TOPICS_PAGE_SIZE) {
          scheduleRefreshRef.current(target);
        }
      } catch (error) {
        if (!isGenCurrent(target, gen)) return;
        if (isTopicListDisabledError(error)) {
          handleDisabled();
          return;
        }
        setEntries((prev) => {
          const cur = prev[target] ?? EMPTY_ENTRY;
          // Surface the empty-section load error only before this partner has ever loaded;
          // keep already-known state (including known-empty) untouched on a flaky background refresh.
          return {
            ...prev,
            [target]: {
              ...cur,
              loadingMore: false,
              retrying: false,
              error: !cur.loaded,
            },
          };
        });
      } finally {
        if (inFlightPageGenRef.current.get(target) === gen) {
          inFlightPageGenRef.current.delete(target);
        }
        inFlightCountRef.current = Math.max(0, inFlightCountRef.current - 1);
        if (inFlightCountRef.current === 0) liveOpsRef.current = [];
      }
    },
    [api, handleDisabled, isGenCurrent, topicsEnabled],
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
        void readPage(current, { preserveWindow: true, fresh: true });
      }, REFRESH_SETTLE_MS);
    },
    [readPage],
  );

  useLayoutEffect(() => {
    scheduleRefreshRef.current = scheduleRefresh;
  }, [scheduleRefresh]);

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

    const recordOp = (
      op:
        | { kind: 'drop'; id: string }
        | { kind: 'rename'; id: string; title: string | null }
        | { kind: 'answer'; id: string; sentence?: TopicSentence | null; sortedAt?: string },
    ) => {
      const seq = ++seqRef.current;
      if (inFlightCountRef.current > 0) {
        liveOpsRef.current.push({ ...op, seq });
      }
    };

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

    const dropHeldRow = (sessionId: string): boolean => {
      let needsRefill = false;
      const current = activeHandleRef.current;
      const prevEntries = entriesRef.current;
      for (const [key, entry] of Object.entries(prevEntries)) {
        if (!entry.rows.some((row) => row.id === sessionId)) continue;
        if (key === current) {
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
      return needsRefill;
    };

    const isHeldInActive = (sessionId: string): boolean => {
      const current = activeHandleRef.current;
      if (!current) return false;
      return entriesRef.current[current]?.rows.some((row) => row.id === sessionId) ?? false;
    };

    const matchesPartnerOrTopicId = (partner: string | null | undefined, sessionId: string, current: string): boolean =>
      partner === current || (partner === undefined && isPartnerTopicId(sessionId));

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
        // Permissions may have narrowed: invalidate in-flight reads and drop all cached rows across
        // every visited partner immediately so unreadable titles/sentences never remain visible.
        invalidateAll();
        setEntries((prev) => (Object.keys(prev).length === 0 ? prev : {}));
        const current = activeHandleRef.current;
        if (!current) return;
        if (isPageHidden()) {
          dirtyWhenHiddenRef.current = true;
        } else {
          void readPage(current, { fresh: true });
        }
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
            recordOp({ kind: 'drop', id });
            const needsRefill = dropHeldRow(id);
            if (needsRefill && current) scheduleRefresh(current);
            return;
          }
          if (current && !isHeldInActive(id) && matchesPartnerOrTopicId(data.partner, id, current)) {
            scheduleRefresh(current);
          }
          return;
        }

        if (sessionActivityInboxAction(data) === 'drop') {
          recordOp({ kind: 'drop', id });
          const needsRefill = dropHeldRow(id);
          if (needsRefill && current) scheduleRefresh(current);
          return;
        }

        if (data.event === 'updated') {
          if (Object.prototype.hasOwnProperty.call(data, 'title')) {
            const title = data.title ?? null;
            recordOp({ kind: 'rename', id, title });
            patchHeldRow(id, (row) => (row.title === title ? row : { ...row, title }));
          }
          return;
        }

        if (data.event === 'created' || data.event === 'restored') {
          if (current && matchesPartnerOrTopicId(data.partner, id, current)) {
            scheduleRefresh(current);
          }
          return;
        }

        if (!listed || data.sorted_at === undefined) return;
        recordOp({ kind: 'answer', id, sentence: data.sentence, sortedAt: data.sorted_at });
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
        recordOp({ kind: 'answer', id, sentence: row.sentence, sortedAt: row.sorted_at });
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
        void readPage(current, { preserveWindow: true, fresh: true });
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, invalidateAll, readPage, scheduleRefresh, shouldSubscribe]);

  const onLoadMore = useCallback(() => {
    const target = activeHandleRef.current;
    if (!target || loadingMoreGenRef.current.has(target)) return;
    const entry = entriesRef.current[target];
    if (!entry || !entry.next || entry.loadingMore) return;

    const cursor = entry.next;
    // Take our own generation so any already-pending background refresh is dropped on settlement
    // rather than folding the expanded list back to 3; ask for one fresh refresh once we settle.
    const supersededRefresh = inFlightPageGenRef.current.has(target);
    inFlightPageGenRef.current.delete(target);
    const mineGen = ++nextGenRef.current;
    genByHandleRef.current.set(target, mineGen);
    const readSeq = ++seqRef.current;
    inFlightCountRef.current += 1;
    loadingMoreGenRef.current.set(target, mineGen);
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
        if (loadingMoreGenRef.current.get(target) === mineGen) {
          loadingMoreGenRef.current.delete(target);
        }
        if (!isGenCurrent(target, mineGen)) return;
        const incoming = applyLiveOps(answer.rows, liveOpsRef.current, readSeq);
        setEntries((prev) => {
          const cur = prev[target];
          if (!cur) return prev;
          return {
            ...prev,
            [target]: {
              ...cur,
              rows: mergePartnerRows(cur.rows, incoming),
              next: answer.next,
              loaded: true,
              loadingMore: false,
              error: false,
              retrying: false,
            },
          };
        });
        if (supersededRefresh) scheduleRefreshRef.current(target);
      } catch (error) {
        if (loadingMoreGenRef.current.get(target) === mineGen) {
          loadingMoreGenRef.current.delete(target);
        }
        if (!isGenCurrent(target, mineGen)) return;
        if (isTopicListDisabledError(error)) {
          handleDisabled();
          return;
        }
        setEntries((prev) => {
          const cur = prev[target];
          if (!cur) return prev;
          return { ...prev, [target]: { ...cur, loadingMore: false } };
        });
        if (supersededRefresh) scheduleRefreshRef.current(target);
      } finally {
        inFlightCountRef.current = Math.max(0, inFlightCountRef.current - 1);
        if (inFlightCountRef.current === 0) liveOpsRef.current = [];
      }
    })();
  }, [api, handleDisabled, isGenCurrent]);

  const onRetry = useCallback(() => {
    const target = activeHandleRef.current;
    if (!target) return;
    if (entriesRef.current[target]?.retrying) return;
    void readPage(target, { retry: true, fresh: true });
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
      retrying: activeEntry.retrying,
      onLoadMore,
      onRetry,
    };
  }, [activeEntry, activeHandle, onLoadMore, onRetry, unreadOf]);
}
