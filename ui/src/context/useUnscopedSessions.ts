import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import type { ApiContextType, WorkbenchEventHandlers, WorkbenchSession } from './ApiContext';
import type { ProjectSessionsState } from './WorkbenchProjectsContext';
import { EXPERIMENTS_CHANGED_EVENT } from '@/lib/experimentsChanged';
import { orderProjectSessions } from '@/lib/sessionPinning';
import { isTopicListOn } from '@/lib/topicList/switchStore';
import { useConsumerActivation } from '@/lib/useConsumerActivation';

const PAGE_SIZE = 8;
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

/**
 * Legacy-list state for the "Not in a Project" (``不在项目里的会话``) group.
 *
 * Strictly inert while the topic-list switch is on: no reads, no timers, no
 * listeners run. While the switch is off and an authorized consumer (owner or
 * member, never a viewer) activates it via ``activate``, it reads
 * ``GET /api/sessions?unscoped=1`` on demand, supports cursor pagination, keeps
 * prior rows on failed refreshes, and gathers SSE/reconnect/experiments triggers
 * into coalesced refreshes.
 */
export function useUnscopedSessions(api: Pick<ApiContextType, 'listSessions'>) {
  const { active, isActive, activate } = useConsumerActivation();
  const [state, setState] = useState<ProjectSessionsState>(EMPTY_UNSCOPED);
  const stateRef = useRef(state);

  const generationRef = useRef(0);
  const inFlightRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const pendingRefreshRef = useRef(false);
  const refreshTimerRef = useRef<{ timer: ReturnType<typeof setTimeout>; firstAt: number } | null>(null);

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
      inFlightRef.current = true;
      pendingRefreshRef.current = false;
      const gen = ++generationRef.current;
      const loadedCount = opts?.forceFirstPage ? 0 : (stateRef.current.sessions?.length ?? 0);
      const limit = Math.max(PAGE_SIZE, Math.min(MAX_REFRESH_LIMIT, loadedCount || PAGE_SIZE));
      try {
        const res = await api.listSessions({
          unscoped: true,
          limit,
          cache: false,
        });
        if (gen !== generationRef.current || isTopicListOn()) return;
        const next: ProjectSessionsState = {
          sessions: res.sessions,
          cursor: res.next_before_id,
          loading: false,
          loadingMore: false,
          error: false,
        };
        stateRef.current = next;
        setState(next);
      } catch {
        if (gen !== generationRef.current || isTopicListOn()) return;
        // Failed read keeps whatever rows it already had (or stays null/hidden if unread).
        setState((prev) => {
          const next = { ...prev, loading: false, loadingMore: false, error: true };
          stateRef.current = next;
          return next;
        });
      } finally {
        inFlightRef.current = false;
        if (pendingRefreshRef.current && gen === generationRef.current && isActive() && !isTopicListOn()) {
          pendingRefreshRef.current = false;
          queueMicrotask(() => {
            void runRefresh();
          });
        }
      }
    },
    [api, clearRefreshTimer, isActive],
  );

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
    const cursor = stateRef.current.cursor;
    if (!cursor || loadingMoreRef.current || inFlightRef.current) return;
    loadingMoreRef.current = true;
    const gen = generationRef.current;
    setState((prev) => {
      const next = { ...prev, loadingMore: true };
      stateRef.current = next;
      return next;
    });
    void api
      .listSessions({
        unscoped: true,
        limit: PAGE_SIZE,
        beforeId: cursor,
        cache: false,
      })
      .then((res) => {
        if (gen !== generationRef.current || isTopicListOn()) return;
        setState((prev) => {
          const existing = prev.sessions ?? [];
          const seen = new Set(existing.map((s) => s.id));
          const merged = [...existing, ...res.sessions.filter((s) => !seen.has(s.id))];
          const next: ProjectSessionsState = {
            sessions: merged,
            cursor: res.next_before_id,
            loading: false,
            loadingMore: false,
            error: false,
          };
          stateRef.current = next;
          return next;
        });
      })
      .catch(() => {
        if (gen !== generationRef.current || isTopicListOn()) return;
        setState((prev) => {
          const next = { ...prev, loadingMore: false };
          stateRef.current = next;
          return next;
        });
      })
      .finally(() => {
        loadingMoreRef.current = false;
      });
  }, [api, isActive]);

  const discard = useCallback(() => {
    clearRefreshTimer();
    generationRef.current += 1;
    inFlightRef.current = false;
    loadingMoreRef.current = false;
    pendingRefreshRef.current = false;
    stateRef.current = EMPTY_UNSCOPED;
    setState(EMPTY_UNSCOPED);
  }, [clearRefreshTimer]);

  const patchRow = useCallback(
    (sessionId: string, patch: (session: WorkbenchSession) => WorkbenchSession, reorder = false) => {
      if (isTopicListOn()) return;
      setState((prev) => {
        if (!prev.sessions) return prev;
        let changed = false;
        const mapped = prev.sessions.map((row) => {
          if (row.id !== sessionId) return row;
          const next = patch(row);
          if (next !== row) changed = true;
          return next;
        });
        if (!changed) return prev;
        const sessions = reorder ? orderProjectSessions(mapped) : mapped;
        const nextState = { ...prev, sessions };
        stateRef.current = nextState;
        return nextState;
      });
    },
    [],
  );

  const removeRow = useCallback((sessionId: string) => {
    if (isTopicListOn()) return;
    setState((prev) => {
      if (!prev.sessions || !prev.sessions.some((s) => s.id === sessionId)) return prev;
      const nextState = { ...prev, sessions: prev.sessions.filter((s) => s.id !== sessionId) };
      stateRef.current = nextState;
      return nextState;
    });
  }, []);

  const onActivity = useCallback(
    (data: SessionActivityPayload) => {
      if (isTopicListOn()) return;
      const inGroup = hasSession(data.session_id);
      const isUnscopedEvent = data.scope_id == null;
      const isLifecycle = data.event === 'created' || data.event === 'archived' || data.event === 'restored';
      if (!inGroup && !isUnscopedEvent && !isLifecycle) return;

      if (data.event === 'archived') {
        if (inGroup) removeRow(data.session_id);
        if (inGroup || isUnscopedEvent) scheduleRefresh();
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
        // A chat may have moved into or out of a Project (scope_id null or previously in group).
        if (inGroup || isUnscopedEvent) scheduleRefresh();
        return;
      }

      if (inGroup || isUnscopedEvent || isLifecycle) {
        scheduleRefresh();
      }
    },
    [hasSession, patchRow, removeRow, scheduleRefresh],
  );

  const onUnreadChanged = useCallback(() => {
    if (isTopicListOn()) return;
    scheduleRefresh();
  }, [scheduleRefresh]);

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

  // Initial load when an authorized legacy consumer mounts while the switch is off.
  useEffect(() => {
    if (!active || isTopicListOn()) return;
    if (stateRef.current.sessions === null) {
      void runRefresh({ forceFirstPage: true });
    }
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

  return useMemo(
    () => ({
      state,
      activate,
      isActive,
      hasSession,
      refresh: runRefresh,
      scheduleRefresh,
      loadMore,
      discard,
      patchRow,
      removeRow,
      onActivity,
      onUnreadChanged,
      onReconnected,
      onSwitchChanged,
    }),
    [
      state,
      activate,
      isActive,
      hasSession,
      runRefresh,
      scheduleRefresh,
      loadMore,
      discard,
      patchRow,
      removeRow,
      onActivity,
      onUnreadChanged,
      onReconnected,
      onSwitchChanged,
    ],
  );
}
