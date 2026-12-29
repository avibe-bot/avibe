import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import type { ApiContextType, WorkbenchEventHandlers, WorkbenchSession } from './ApiContext';
import type { ProjectSessionsState } from './WorkbenchProjectsContext';
import { isBotSessionId } from '@/lib/bots';
import { EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { orderProjectSessions } from '@/lib/sessionPinning';
import { isTopicListOn } from '@/lib/topicList/switchStore';
import { useConsumerActivation } from '@/lib/useConsumerActivation';
import { WORKBENCH_LIST_PAGE_SIZE } from '@/lib/workbenchListPageSize';

const PAGE_SIZE = WORKBENCH_LIST_PAGE_SIZE;
const MAX_REFRESH_LIMIT = 200;
const REFRESH_DEBOUNCE_MS = 150;
const REFRESH_MAX_WAIT_MS = 600;

const EMPTY_UNSCOPED: ProjectSessionsState = {
  sessions: null,
  loading: false,
  loadingMore: false,
  cursor: null,
  error: false,
};

type SessionActivityPayload = Parameters<NonNullable<WorkbenchEventHandlers['onSessionActivity']>>[0];

function isSupportedUnscopedPage(rows: WorkbenchSession[]): boolean {
  // Older servers ignore `unscoped=1` and return rows without `unread` (often
  // belonging to Projects). Require `unread: number` on every returned row so
  // an older server never duplicates Project chats into this group.
  return rows.length === 0 || rows.every((row) => typeof row.unread === 'number');
}

function sameSessionRow(a: WorkbenchSession, b: WorkbenchSession): boolean {
  return (
    a.id === b.id &&
    a.scope_id === b.scope_id &&
    a.project_id === b.project_id &&
    a.title === b.title &&
    a.pinned === b.pinned &&
    a.agent_status === b.agent_status &&
    a.context_edited === b.context_edited &&
    a.unread === b.unread &&
    a.status === b.status &&
    a.native_session_id === b.native_session_id &&
    a.last_active_at === b.last_active_at &&
    a.updated_at === b.updated_at
  );
}

function sameUnscopedState(a: ProjectSessionsState, b: ProjectSessionsState): boolean {
  if (
    a.cursor !== b.cursor ||
    a.loading !== b.loading ||
    a.loadingMore !== b.loadingMore ||
    a.error !== b.error
  ) {
    return false;
  }
  if (a.sessions === b.sessions) return true;
  if (!a.sessions || !b.sessions || a.sessions.length !== b.sessions.length) return false;
  for (let i = 0; i < a.sessions.length; i += 1) {
    if (!sameSessionRow(a.sessions[i], b.sessions[i])) return false;
  }
  return true;
}

export interface UnscopedSessionsActions {
  activate: () => () => void;
  isActive: () => boolean;
  hasSession: (sessionId: string) => boolean;
  refresh: (opts?: { forceFirstPage?: boolean }) => Promise<void>;
  ensureLoaded: () => void;
  scheduleRefresh: () => void;
  loadMore: () => void;
  discard: () => void;
  patchRow: (sessionId: string, patch: (session: WorkbenchSession) => WorkbenchSession, reorder?: boolean) => void;
  removeRow: (sessionId: string) => void;
  onActivity: (data: SessionActivityPayload) => void;
  onReconnected: () => void;
  onSwitchChanged: (topicListOn: boolean) => void;
}

/**
 * Legacy-list state for the "Not in a Project" (``不在项目里的会话``) group.
 *
 * Returns ``{ state, actions }`` with ``actions`` referentially stable across
 * data updates so provider callbacks, action consumers, and snapshot effects
 * never re-run when unscoped rows land or refresh.
 *
 * Strictly inert while the topic-list switch is on: no reads, no timers, no
 * listeners run. While the switch is off and an authorized consumer (owner or
 * member, never a viewer) activates it via ``actions.activate``, it reads
 * ``GET /api/sessions?unscoped=1`` on every activation, guards against older
 * servers that ignore ``unscoped=1``, supports cursor pagination (including
 * either overlap order between Load more and a re-read), fences in-flight reads
 * against newer local patches/removals, keeps prior rows on failed refreshes,
 * and gathers SSE/reconnect/experiments triggers into coalesced refreshes.
 */
export function useUnscopedSessions(api: Pick<ApiContextType, 'listSessions'>): {
  state: ProjectSessionsState;
  actions: UnscopedSessionsActions;
} {
  const { active, isActive, activate } = useConsumerActivation();
  const [state, setState] = useState<ProjectSessionsState>(EMPTY_UNSCOPED);
  const stateRef = useRef(state);

  const generationRef = useRef(0);
  const inFlightRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const pendingRefreshRef = useRef(false);
  const pendingLoadMoreRef = useRef(false);
  const mutatedDuringFlightRef = useRef(false);
  const loadMoreMutatedRef = useRef(false);
  const minRefreshCountRef = useRef(0);
  const refreshTimerRef = useRef<{ timer: ReturnType<typeof setTimeout>; firstAt: number } | null>(null);

  // Single state-write path: always starts from `stateRef.current` so ref and
  // React state never diverge and identical answers cause zero re-renders.
  const commitState = useCallback((next: ProjectSessionsState) => {
    if (sameUnscopedState(stateRef.current, next)) return;
    stateRef.current = next;
    setState(next);
  }, []);

  const clearRefreshTimer = useCallback(() => {
    const existing = refreshTimerRef.current;
    if (!existing) return;
    clearTimeout(existing.timer);
    refreshTimerRef.current = null;
  }, []);

  const hasSession = useCallback(
    (sessionId: string) => Boolean(stateRef.current.sessions?.some((s) => s.id === sessionId)),
    [],
  );

  const runLoadMoreRef = useRef<() => void>(() => {});

  // Refreshed asynchronously only (never calls setState before `await`) so calling
  // it from mount / activation effects never trips react-hooks/set-state-in-effect.
  const runRefresh = useCallback(
    async function runRefresh(opts?: { forceFirstPage?: boolean }) {
      if (isTopicListOn() || !isActive()) return;
      if (inFlightRef.current) {
        pendingRefreshRef.current = true;
        return;
      }
      clearRefreshTimer();
      // If a Load more request was already in flight when this re-read started,
      // supersede it (generation bump below drops its answer) and remember the
      // Load more wish so paging continues cleanly on the fresh cursor after us.
      if (loadingMoreRef.current) {
        pendingLoadMoreRef.current = true;
        loadingMoreRef.current = false;
      }
      inFlightRef.current = true;
      pendingRefreshRef.current = false;
      mutatedDuringFlightRef.current = false;
      const gen = ++generationRef.current;
      const loadedCount = opts?.forceFirstPage ? 0 : (stateRef.current.sessions?.length ?? 0);
      const targetCount = opts?.forceFirstPage ? 0 : Math.max(loadedCount, minRefreshCountRef.current);
      const limit = Math.max(PAGE_SIZE, Math.min(MAX_REFRESH_LIMIT, targetCount || PAGE_SIZE));
      try {
        const res = await api.listSessions({
          unscoped: true,
          limit,
          cache: false,
        });
        if (gen !== generationRef.current || isTopicListOn()) return;
        // A newer patch/removal arrived while this read was in flight: do not
        // overwrite the newer local state with an older server snapshot; the
        // queued follow-up refresh in `finally` will converge cleanly.
        if (mutatedDuringFlightRef.current) return;

        minRefreshCountRef.current = 0;
        const rawRows = Array.isArray(res?.sessions) ? res.sessions : [];
        if (!isSupportedUnscopedPage(rawRows)) {
          // Older server ignored `unscoped=1` (rows lack `unread`): no group, no cursor.
          commitState({
            sessions: [],
            cursor: null,
            loading: false,
            loadingMore: false,
            error: false,
          });
          return;
        }
        const unscopedOnly = rawRows.filter((row) => row.scope_id === null);
        const hadScopedRow = unscopedOnly.length !== rawRows.length;
        const nextCursor = hadScopedRow ? null : (res.next_before_id ?? null);
        const keepLoadingMore = pendingLoadMoreRef.current && nextCursor !== null;
        commitState({
          sessions: unscopedOnly,
          cursor: nextCursor,
          loading: false,
          loadingMore: keepLoadingMore,
          error: false,
        });
      } catch {
        if (gen !== generationRef.current || isTopicListOn()) return;
        // Failed read keeps whatever rows it already had (or stays null/hidden if unread).
        const cur = stateRef.current;
        commitState({
          ...cur,
          loading: false,
          loadingMore: pendingLoadMoreRef.current && cur.cursor !== null ? cur.loadingMore : false,
          error: true,
        });
      } finally {
        // Only clear inFlightRef and schedule follow-up work for our own generation
        // so an older superseded read never clobbers a newer read's in-flight flag.
        if (gen === generationRef.current) {
          inFlightRef.current = false;
          if (isActive() && !isTopicListOn()) {
            if (pendingRefreshRef.current) {
              pendingRefreshRef.current = false;
              queueMicrotask(() => {
                void runRefresh();
              });
            } else if (pendingLoadMoreRef.current) {
              pendingLoadMoreRef.current = false;
              if (stateRef.current.cursor) {
                queueMicrotask(() => {
                  runLoadMoreRef.current();
                });
              } else {
                commitState({ ...stateRef.current, loadingMore: false });
              }
            }
          }
        }
      }
    },
    [api, clearRefreshTimer, commitState, isActive],
  );

  const ensureLoaded = useCallback(() => {
    if (isTopicListOn() || !isActive()) return;
    if (stateRef.current.sessions === null || stateRef.current.error) {
      void runRefresh();
    }
  }, [isActive, runRefresh]);

  const scheduleRefresh = useCallback(() => {
    if (isTopicListOn() || !isActive()) return;
    if (inFlightRef.current) {
      clearRefreshTimer();
      pendingRefreshRef.current = true;
      return;
    }
    const now = Date.now();
    const existing = refreshTimerRef.current;
    const firstAt = existing?.firstAt ?? now;
    if (existing) clearTimeout(existing.timer);
    const remainingMax = Math.max(0, REFRESH_MAX_WAIT_MS - (now - firstAt));
    const delay = Math.min(REFRESH_DEBOUNCE_MS, remainingMax);
    const timer = setTimeout(() => {
      refreshTimerRef.current = null;
      void runRefresh();
    }, delay);
    refreshTimerRef.current = { timer, firstAt };
  }, [clearRefreshTimer, isActive, runRefresh]);

  const loadMore = useCallback(() => {
    if (isTopicListOn() || !isActive()) return;
    if (inFlightRef.current) {
      // Remember a Load more click made while a re-read is in flight so paging
      // continues automatically once the re-read finishes.
      pendingLoadMoreRef.current = true;
      commitState({ ...stateRef.current, loadingMore: true });
      return;
    }
    const cursor = stateRef.current.cursor;
    if (!cursor || loadingMoreRef.current) return;
    loadingMoreRef.current = true;
    loadMoreMutatedRef.current = false;
    const gen = generationRef.current;
    commitState({ ...stateRef.current, loadingMore: true });
    void api
      .listSessions({
        unscoped: true,
        limit: PAGE_SIZE,
        beforeId: cursor,
        cache: false,
      })
      .then((res) => {
        if (gen !== generationRef.current || isTopicListOn()) return;
        const rawRows = Array.isArray(res?.sessions) ? res.sessions : [];
        if (!isSupportedUnscopedPage(rawRows)) {
          commitState({ ...stateRef.current, cursor: null, loadingMore: false });
          return;
        }
        const unscopedOnly = rawRows.filter((row) => row.scope_id === null);
        // A newer patch/removal arrived while this page was in flight: avoid
        // flashing stale status from the older page; remember the expanded row
        // target so the follow-up refresh in `finally` reloads both pages fresh.
        if (loadMoreMutatedRef.current) {
          const curCount = stateRef.current.sessions?.length ?? 0;
          minRefreshCountRef.current = Math.max(
            minRefreshCountRef.current,
            curCount + unscopedOnly.length,
          );
          return;
        }
        const hadScopedRow = unscopedOnly.length !== rawRows.length;
        const cur = stateRef.current;
        const existing = cur.sessions ?? [];
        const seen = new Set(existing.map((s) => s.id));
        const merged = [...existing, ...unscopedOnly.filter((s) => !seen.has(s.id))];
        commitState({
          sessions: merged,
          cursor: hadScopedRow ? null : (res.next_before_id ?? null),
          loading: false,
          loadingMore: false,
          error: false,
        });
      })
      .catch(() => {
        if (gen !== generationRef.current || isTopicListOn()) return;
        commitState({ ...stateRef.current, loadingMore: false });
      })
      .finally(() => {
        // Only clear loadingMoreRef and drain pendingRefreshRef for our own
        // generation so a superseded page settling late cannot clobber a newer one.
        if (gen === generationRef.current) {
          loadingMoreRef.current = false;
          loadMoreMutatedRef.current = false;
          if (pendingRefreshRef.current && !inFlightRef.current && isActive() && !isTopicListOn()) {
            pendingRefreshRef.current = false;
            queueMicrotask(() => {
              void runRefresh();
            });
          }
        }
      });
  }, [api, commitState, isActive, runRefresh]);

  useEffect(() => {
    runLoadMoreRef.current = loadMore;
  }, [loadMore]);

  const discard = useCallback(() => {
    clearRefreshTimer();
    generationRef.current += 1;
    inFlightRef.current = false;
    loadingMoreRef.current = false;
    pendingRefreshRef.current = false;
    pendingLoadMoreRef.current = false;
    mutatedDuringFlightRef.current = false;
    loadMoreMutatedRef.current = false;
    minRefreshCountRef.current = 0;
    commitState(EMPTY_UNSCOPED);
  }, [clearRefreshTimer, commitState]);

  const patchRow = useCallback(
    (sessionId: string, patch: (session: WorkbenchSession) => WorkbenchSession, reorder = false) => {
      if (isTopicListOn() || isBotSessionId(sessionId)) return;
      // Even if `sessionId` is not yet in `stateRef.current.sessions`, an active
      // read may be about to land that exact chat with an older status; mark the
      // read for one more pass so the newer status is never overwritten.
      if (inFlightRef.current || loadingMoreRef.current) {
        if (inFlightRef.current) mutatedDuringFlightRef.current = true;
        if (loadingMoreRef.current) loadMoreMutatedRef.current = true;
        pendingRefreshRef.current = true;
      }
      const cur = stateRef.current;
      if (!cur.sessions) return;
      let changed = false;
      const mapped = cur.sessions.map((row) => {
        if (row.id !== sessionId) return row;
        const next = patch(row);
        if (next !== row) changed = true;
        return next;
      });
      if (!changed) return;
      const sessions = reorder ? orderProjectSessions(mapped) : mapped;
      commitState({ ...cur, sessions });
    },
    [commitState],
  );

  const removeRow = useCallback(
    (sessionId: string) => {
      if (isTopicListOn() || isBotSessionId(sessionId)) return;
      if (inFlightRef.current || loadingMoreRef.current) {
        if (inFlightRef.current) mutatedDuringFlightRef.current = true;
        if (loadingMoreRef.current) loadMoreMutatedRef.current = true;
        pendingRefreshRef.current = true;
      }
      const cur = stateRef.current;
      if (!cur.sessions || !cur.sessions.some((s) => s.id === sessionId)) return;
      commitState({ ...cur, sessions: cur.sessions.filter((s) => s.id !== sessionId) });
    },
    [commitState],
  );

  const onActivity = useCallback(
    (data: SessionActivityPayload) => {
      if (isTopicListOn()) return;
      // Partner main chats and partner topics never belong in this group.
      const visibility = data.visibility as string | undefined;
      if (isBotSessionId(data.session_id) || visibility === 'topic') return;

      const inGroup = hasSession(data.session_id);
      const isNullScope = data.scope_id === null;

      if (data.event === 'created' || data.event === 'restored') {
        if (isNullScope) scheduleRefresh();
        return;
      }

      if (data.event === 'archived') {
        if (inGroup) {
          removeRow(data.session_id);
          scheduleRefresh();
        }
        return;
      }

      if (data.event === 'updated') {
        const hasTitle = Object.prototype.hasOwnProperty.call(data, 'title');
        const hasPinned = typeof data.pinned === 'boolean';
        if (inGroup && (hasTitle || hasPinned)) {
          const nextTitle = data.title ?? null;
          patchRow(
            data.session_id,
            (session) => {
              const titleChanged = hasTitle && session.title !== nextTitle;
              const pinnedChanged = hasPinned && session.pinned !== data.pinned;
              if (!titleChanged && !pinnedChanged) return session;
              return {
                ...session,
                ...(titleChanged ? { title: nextTitle } : {}),
                ...(pinnedChanged ? { pinned: data.pinned as boolean } : {}),
              };
            },
            hasPinned,
          );
          if (hasPinned) scheduleRefresh();
          return;
        }
        // Move into or out of a Project: either it stood in the group or now has null scope.
        if (inGroup || isNullScope) scheduleRefresh();
        return;
      }

      if (inGroup || isNullScope) {
        scheduleRefresh();
      }
    },
    [hasSession, patchRow, removeRow, scheduleRefresh],
  );

  const onReconnected = useCallback(() => {
    if (isTopicListOn()) return;
    scheduleRefresh();
  }, [scheduleRefresh]);

  const onSwitchChanged = useCallback(
    (topicListOn: boolean) => {
      discard();
      if (!topicListOn && isActive()) {
        void runRefresh({ forceFirstPage: true });
      }
    },
    [discard, isActive, runRefresh],
  );

  // Re-read on every activation (cold start, phone Back from chat, desktop Back
  // from Settings) while keeping existing rows and loaded length on screen.
  useEffect(() => {
    if (!active || isTopicListOn()) return;
    void runRefresh();
  }, [active, runRefresh]);

  // Re-read on experiments.changed while active and the topic-list switch is off.
  useEffect(() => {
    if (!active || isTopicListOn()) return;
    const onExperimentsChanged = () => {
      if (!isTopicListOn()) scheduleRefresh();
    };
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);
    return () => {
      window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);
    };
  }, [active, scheduleRefresh]);

  // Clean up any pending debounce timer on unmount.
  useEffect(() => () => clearRefreshTimer(), [clearRefreshTimer]);

  // Stable handle with functions ONLY (never depends on `state`).
  const actions = useMemo<UnscopedSessionsActions>(
    () => ({
      activate,
      isActive,
      hasSession,
      refresh: runRefresh,
      ensureLoaded,
      scheduleRefresh,
      loadMore,
      discard,
      patchRow,
      removeRow,
      onActivity,
      onReconnected,
      onSwitchChanged,
    }),
    [
      activate,
      isActive,
      hasSession,
      runRefresh,
      ensureLoaded,
      scheduleRefresh,
      loadMore,
      discard,
      patchRow,
      removeRow,
      onActivity,
      onReconnected,
      onSwitchChanged,
    ],
  );

  return { state, actions };
}
