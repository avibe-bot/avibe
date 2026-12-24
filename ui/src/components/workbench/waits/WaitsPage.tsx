import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams } from 'react-router-dom';

import {
  ApiError,
  useApi,
  type HarnessRun,
  type HarnessTask,
  type HarnessWaitCounts,
  type HarnessWaitGroup,
  type HarnessWaitRow,
  type HarnessWaitsResult,
  type HarnessWatch,
  type VibeAgentBrief,
} from '../../../context/ApiContext';
import { useBots } from '../../../context/BotsContext';
import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import type { Bot } from '@/lib/bots';
import { errorMessage } from '@/lib/errorMessage';
import { useKnownEffortMenus } from '../../../lib/modelLabelMemory';
import { useLatestRef } from '../../../lib/useLatestRef';
import { useVisibleNow } from '../../../lib/useVisibleNow';
import { CreateViaChatDialog } from '../CreateViaChatDialog';
import { loadHarnessAgentCatalog } from '../harnessAgents';
import {
  DEFAULT_WAIT_GROUP,
  formatOpenedWait,
  formatWaitRow,
  openedWaitGroup,
  waitSelectionKey,
  type WaitKey,
} from './waitsModel';
import { WaitOpenView, type WaitRunNowFeedback } from './WaitOpenView';
import { WaitsPageView } from './WaitsPageView';

const PAGE_LIMIT = 30;
const SEARCH_DEBOUNCE_MS = 300;
const EVENT_COALESCE_MS = 250;
const EVENT_MIN_INTERVAL_MS = 5000;

const EMPTY_COUNTS: HarnessWaitCounts = {
  waiting: 0,
  problem: 0,
  paused: 0,
  finished: 0,
};

function findScrollParent(node: HTMLElement | null): HTMLElement | null {
  let current = node?.parentElement ?? null;
  while (current) {
    const style = window.getComputedStyle(current);
    if (style.overflowY === 'auto' || style.overflowY === 'scroll') {
      return current;
    }
    current = current.parentElement;
  }
  return (document.scrollingElement as HTMLElement | null) ?? null;
}

function selectionFromParams(params: URLSearchParams): WaitKey | null {
  const taskId = params.get('task');
  if (taskId) return { kind: 'task', id: taskId };
  const watchId = params.get('watch');
  if (watchId) return { kind: 'watch', id: watchId };
  const defId = params.get('definition');
  if (defId) {
    const tab = params.get('tab');
    return { kind: tab === 'watches' ? 'watch' : 'task', id: defId };
  }
  return null;
}

type DeferredListSnapshot = {
  queryKey: string;
  result: HarnessWaitsResult;
};

type OpenedDetailState = {
  key: string;
  item: HarnessTask | HarnessWatch | null;
  kind: 'task' | 'watch' | null;
  runs: HarnessRun[];
  detailLoaded: boolean;
  runsLoaded: boolean;
  error: string | null;
};

type ScopedValue<T> = {
  key: string | null;
  value: T;
};

export function WaitsPage() {
  const { t } = useTranslation();
  const api = useApi();
  const { bots, displayName } = useBots();
  const { capabilities } = useInstanceAuthorization();
  const canManageBanner = capabilities.can_manage_instance;
  const canEdit = capabilities.can_use_agents;
  const canCreate = capabilities.can_use_agents && capabilities.can_chat;
  const now = useVisibleNow();

  const [searchParams, setSearchParams] = useSearchParams();
  const ownerParam = searchParams.get('owner') || searchParams.get('session') || undefined;
  const selection = useMemo(() => selectionFromParams(searchParams), [searchParams]);
  const selectionKey = selection ? waitSelectionKey(selection.kind, selection.id) : null;

  const [group, setGroup] = useState<HarnessWaitGroup>(DEFAULT_WAIT_GROUP);
  const [search, setSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [pageState, setPageState] = useState<{ owner: string | undefined; page: number }>({
    owner: ownerParam,
    page: 1,
  });
  const page = pageState.owner === ownerParam ? pageState.page : 1;

  const [waits, setWaits] = useState<HarnessWaitRow[]>([]);
  const [counts, setCounts] = useState<HarnessWaitCounts>(EMPTY_COUNTS);
  const [total, setTotal] = useState(0);
  const [serverHasMore, setServerHasMore] = useState<boolean | null>(null);
  const [hasLoadedList, setHasLoadedList] = useState(false);
  const [listError, setListError] = useState<string | null>(null);

  const [openedState, setOpenedState] = useState<OpenedDetailState | null>(null);
  const activeOpened = openedState && openedState.key === selectionKey ? openedState : null;
  const openedItem = activeOpened?.item ?? null;
  const openedKind = activeOpened?.kind ?? null;
  const openedRuns = useMemo(() => activeOpened?.runs ?? [], [activeOpened]);
  const detailLoading = Boolean(selectionKey && !activeOpened?.detailLoaded);
  const runsLoading = Boolean(selectionKey && !activeOpened?.runsLoaded);
  const detailError = activeOpened?.error ?? null;

  const [mutating, setMutating] = useState(false);
  const [runningNowState, setRunningNowState] = useState<ScopedValue<boolean>>({
    key: null,
    value: false,
  });
  const [runNowFeedbackState, setRunNowFeedbackState] = useState<ScopedValue<WaitRunNowFeedback | null>>({
    key: null,
    value: null,
  });
  const [actionErrorState, setActionErrorState] = useState<ScopedValue<string | null>>({
    key: null,
    value: null,
  });
  const runningNow = runningNowState.key === selectionKey ? runningNowState.value : false;
  const runNowFeedback = runNowFeedbackState.key === selectionKey ? runNowFeedbackState.value : null;
  const actionError = actionErrorState.key === selectionKey ? actionErrorState.value : null;

  const [agentsByName, setAgentsByName] = useState<Record<string, VibeAgentBrief>>({});
  const [createOpen, setCreateOpen] = useState(false);

  const [bannerEnabled, setBannerEnabled] = useState(true);
  const [bannerPending, setBannerPending] = useState(false);

  // Refs for coalesced live updates, pointer hold, in-flight run-now guard, and scroll restoration.
  const rootRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);
  const shouldRestoreScrollRef = useRef(false);

  const listSeqRef = useRef(0);
  const listInFlightRef = useRef(false);
  const listPendingBackgroundRef = useRef(false);
  const lastListReadAtRef = useRef(0);
  const detailSeqRef = useRef(0);
  const runningNowKeyRef = useRef<string | null>(null);

  const pointerInsideRef = useRef(false);
  const pointerDownRef = useRef(false);
  const deferredListRef = useRef<DeferredListSnapshot | null>(null);
  const coalesceTimerRef = useRef<number | null>(null);

  const queryKey = `${group}\0${ownerParam ?? ''}\0${debouncedSearch}\0${page}`;
  const queryKeyRef = useLatestRef(queryKey);
  const pageRef = useLatestRef(page);
  const selectionRef = useLatestRef(selection);

  // Debounce search input (~300ms after the user stops typing).
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSearch(search.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [search]);

  // Restore scroll position on phone after returning from an opened item.
  useLayoutEffect(() => {
    if (!selection && shouldRestoreScrollRef.current) {
      shouldRestoreScrollRef.current = false;
      const scroller = findScrollParent(rootRef.current);
      if (scroller) scroller.scrollTop = savedScrollTopRef.current;
    }
  }, [selection]);

  // Read global background-work banner preference once.
  useEffect(() => {
    let cancelled = false;
    api
      .getWorkbenchPrefs()
      .then((prefs) => {
        if (!cancelled) setBannerEnabled(prefs?.background_work_banner_enabled !== false);
      })
      .catch(() => {
        /* keep default ON */
      });
    return () => {
      cancelled = true;
    };
  }, [api]);

  // Load optional Agent catalog for resolving Agent metadata in 「更多」.
  useEffect(() => {
    let cancelled = false;
    loadHarnessAgentCatalog(api)
      .then((agents) => {
        if (!cancelled) setAgentsByName(agents);
      })
      .catch(() => {
        /* optional metadata */
      });
    return () => {
      cancelled = true;
    };
  }, [api]);

  const onToggleBanner = useCallback(
    async (next: boolean) => {
      if (!canManageBanner) return;
      setBannerEnabled(next);
      setBannerPending(true);
      try {
        const prefs = await api.setBackgroundWorkBannerEnabled(next);
        setBannerEnabled(prefs?.background_work_banner_enabled !== false);
      } catch {
        setBannerEnabled(!next);
      } finally {
        setBannerPending(false);
      }
    },
    [api, canManageBanner],
  );

  const applyListResult = useCallback((result: HarnessWaitsResult) => {
    setWaits(Array.isArray(result.waits) ? result.waits : []);
    setCounts({
      waiting: result.counts?.waiting ?? 0,
      problem: result.counts?.problem ?? 0,
      paused: result.counts?.paused ?? 0,
      finished: result.counts?.finished ?? 0,
    });
    setTotal(typeof result.total === 'number' ? result.total : 0);
    setServerHasMore(typeof result.has_more === 'boolean' ? result.has_more : null);
    setHasLoadedList(true);
    setListError(null);
  }, []);

  const isListHeld = useCallback(
    () => pointerInsideRef.current || pointerDownRef.current,
    [],
  );

  const flushDeferredList = useCallback(() => {
    if (isListHeld()) return;
    const pending = deferredListRef.current;
    if (!pending) return;
    deferredListRef.current = null;
    if (pending.queryKey === queryKeyRef.current) {
      applyListResult(pending.result);
    }
  }, [applyListResult, isListHeld, queryKeyRef]);

  const onListPointerEnter = useCallback(() => {
    pointerInsideRef.current = true;
  }, []);

  const onListPointerLeave = useCallback(() => {
    pointerInsideRef.current = false;
    flushDeferredList();
  }, [flushDeferredList]);

  const onListPointerDown = useCallback(() => {
    pointerDownRef.current = true;
  }, []);

  const onListPointerUp = useCallback(() => {
    pointerDownRef.current = false;
    flushDeferredList();
  }, [flushDeferredList]);

  const fetchListRef = useRef<(opts?: { background?: boolean }) => Promise<void>>(async () => {});
  const scheduleCoalescedRefreshRef = useRef<(includeOpened: boolean) => void>(() => {});

  const fetchList = useCallback(
    (opts?: { background?: boolean }): Promise<void> => {
      const background = opts?.background === true;
      // Keep rows stable when the user has scrolled into page 2+ on background events.
      if (background && page > 1) {
        return Promise.resolve();
      }
      const reqQueryKey = `${group}\0${ownerParam ?? ''}\0${debouncedSearch}\0${page}`;
      const seq = listSeqRef.current + 1;
      listSeqRef.current = seq;
      listInFlightRef.current = true;
      lastListReadAtRef.current = Date.now();
      if (!background) {
        deferredListRef.current = null;
      }
      return api
        .listHarnessWaits(
          {
            group,
            owner: ownerParam,
            q: debouncedSearch || undefined,
            page,
            limit: PAGE_LIMIT,
          },
          { handleError: false, cache: false },
        )
        .then(
          (result) => {
            if (listSeqRef.current !== seq) return;
            if (background && (isListHeld() || pageRef.current > 1)) {
              deferredListRef.current = { queryKey: reqQueryKey, result };
              return;
            }
            setWaits(Array.isArray(result.waits) ? result.waits : []);
            setCounts({
              waiting: result.counts?.waiting ?? 0,
              problem: result.counts?.problem ?? 0,
              paused: result.counts?.paused ?? 0,
              finished: result.counts?.finished ?? 0,
            });
            setTotal(typeof result.total === 'number' ? result.total : 0);
            setServerHasMore(typeof result.has_more === 'boolean' ? result.has_more : null);
            setHasLoadedList(true);
            setListError(null);
          },
          (err) => {
            if (listSeqRef.current !== seq) return;
            setHasLoadedList(true);
            setListError(t('waits.loadError') || errorMessage(err) || String(err));
          },
        )
        .finally(() => {
          if (listSeqRef.current === seq) {
            listInFlightRef.current = false;
            if (listPendingBackgroundRef.current) {
              listPendingBackgroundRef.current = false;
              if (document.visibilityState !== 'hidden') {
                scheduleCoalescedRefreshRef.current(false);
              }
            }
          }
        });
    },
    [api, debouncedSearch, group, isListHeld, ownerParam, page, pageRef, t],
  );

  useEffect(() => {
    fetchListRef.current = fetchList;
  }, [fetchList]);

  // Fetch list on open and whenever query parameters change.
  useEffect(() => {
    void fetchList({ background: false });
  }, [fetchList]);

  // Fetch the opened Task or Watch and its last 5 runs.
  const fetchOpened = useCallback(
    async (target: WaitKey) => {
      const targetKey = waitSelectionKey(target.kind, target.id);
      const seq = detailSeqRef.current + 1;
      detailSeqRef.current = seq;

      const itemPromise =
        target.kind === 'task'
          ? api.getHarnessTask(target.id, { handleError: false }).then((r) => r.task)
          : api.getHarnessWatch(target.id, { handleError: false }).then((r) => r.watch);
      const runsPromise = api
        .listHarnessRuns({ definitionId: target.id, limit: 5 }, { handleError: false })
        .then((r) => (Array.isArray(r.runs) ? r.runs : []));

      const [itemResult, runsResult] = await Promise.allSettled([itemPromise, runsPromise]);
      if (detailSeqRef.current !== seq) return;

      setOpenedState((prev) => {
        const samePrev = prev && prev.key === targetKey ? prev : null;
        let nextItem = samePrev?.item ?? null;
        let nextKind = samePrev?.kind ?? null;
        let nextError: string | null = null;
        if (itemResult.status === 'fulfilled') {
          nextItem = itemResult.value;
          nextKind = target.kind;
        } else {
          const err = itemResult.reason;
          if (err instanceof ApiError && err.status === 404) {
            nextItem = null;
            nextKind = null;
            nextError = t('waits.open.notFound');
          } else {
            nextError = t('waits.open.loadError');
          }
        }
        const nextRuns = runsResult.status === 'fulfilled' ? runsResult.value : (samePrev?.runs ?? []);
        return {
          key: targetKey,
          item: nextItem,
          kind: nextKind,
          runs: nextRuns,
          detailLoaded: true,
          runsLoaded: true,
          error: nextError,
        };
      });
    },
    [api, t],
  );

  const fetchOpenedRef = useLatestRef(fetchOpened);

  useEffect(() => {
    if (!selection) return;
    void fetchOpened(selection);
  }, [selection, fetchOpened]);

  const scheduleCoalescedRefresh = useCallback(
    (includeOpened: boolean) => {
      if (document.visibilityState === 'hidden') return;
      if (coalesceTimerRef.current !== null) return;
      const elapsed = Date.now() - lastListReadAtRef.current;
      const delay = Math.max(EVENT_COALESCE_MS, EVENT_MIN_INTERVAL_MS - elapsed);
      coalesceTimerRef.current = window.setTimeout(() => {
        coalesceTimerRef.current = null;
        if (document.visibilityState === 'hidden') return;
        if (pageRef.current === 1) {
          if (listInFlightRef.current) {
            listPendingBackgroundRef.current = true;
          } else {
            void fetchListRef.current({ background: true });
          }
        }
        if (selectionRef.current && includeOpened) {
          void fetchOpenedRef.current(selectionRef.current);
        }
      }, delay);
    },
    [fetchOpenedRef, pageRef, selectionRef],
  );

  useEffect(() => {
    scheduleCoalescedRefreshRef.current = scheduleCoalescedRefresh;
  }, [scheduleCoalescedRefresh]);

  // Subscribe to `definitions.updated` (gathered so an event storm triggers one read)
  // and refresh opened runs on `runs.updated` when an item is open.
  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      onDefinitionsUpdated: () => {
        scheduleCoalescedRefresh(true);
      },
      onRunsUpdated: () => {
        if (selectionRef.current) {
          scheduleCoalescedRefresh(true);
        }
      },
    });
    return () => {
      disconnect();
      if (coalesceTimerRef.current !== null) {
        window.clearTimeout(coalesceTimerRef.current);
        coalesceTimerRef.current = null;
      }
    };
  }, [api, scheduleCoalescedRefresh, selectionRef]);

  // Refresh once when the page comes back to the front; no reads while hidden.
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return;
      if (coalesceTimerRef.current !== null) {
        window.clearTimeout(coalesceTimerRef.current);
        coalesceTimerRef.current = null;
      }
      if (pageRef.current === 1) {
        void fetchListRef.current({ background: true });
      }
      if (selectionRef.current) {
        void fetchOpenedRef.current(selectionRef.current);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [fetchOpenedRef, pageRef, selectionRef]);

  // Bot lookup maps.
  const botsByHandle = useMemo(() => {
    const map = new Map<string, Bot>();
    for (const bot of bots) map.set(bot.handle, bot);
    return map;
  }, [bots]);

  const botsBySessionId = useMemo(() => {
    const map = new Map<string, Bot>();
    for (const bot of bots) map.set(bot.session_id, bot);
    return map;
  }, [bots]);

  const mainDefaultName = t('bots.mainDefaultName', { defaultValue: 'Vibey' });

  const rowModels = useMemo(
    () =>
      waits.map((row) =>
        formatWaitRow(row, {
          group,
          botsByHandle,
          mainDefaultName,
          t,
          now,
        }),
      ),
    [waits, group, botsByHandle, mainDefaultName, t, now],
  );

  const ownerFilterLabel = useMemo(() => {
    if (!ownerParam) return null;
    const bot = botsBySessionId.get(ownerParam);
    if (bot) return displayName(bot);
    const matchingRow = waits.find((row) => row.owner?.session_id === ownerParam);
    if (matchingRow?.owner?.title) return matchingRow.owner.title;
    return ownerParam;
  }, [ownerParam, botsBySessionId, displayName, waits]);

  const openedAgent = openedItem?.agent_name ? agentsByName[openedItem.agent_name] : undefined;
  const effortMenus = useKnownEffortMenus(openedAgent?.backend ?? null);

  const openedModel = useMemo(() => {
    if (!openedItem || !openedKind) return null;
    return formatOpenedWait(openedItem, openedKind, openedRuns, {
      botsByHandle,
      botsBySessionId,
      mainDefaultName,
      agent: openedAgent,
      effortMenus,
      t,
      now,
    });
  }, [
    openedItem,
    openedKind,
    openedRuns,
    botsByHandle,
    botsBySessionId,
    mainDefaultName,
    openedAgent,
    effortMenus,
    t,
    now,
  ]);

  const handleGroupChange = useCallback(
    (next: HarnessWaitGroup) => {
      setGroup(next);
      setPageState({ owner: ownerParam, page: 1 });
      deferredListRef.current = null;
    },
    [ownerParam],
  );

  const handleSearchChange = useCallback(
    (next: string) => {
      setSearch(next);
      setPageState({ owner: ownerParam, page: 1 });
      deferredListRef.current = null;
    },
    [ownerParam],
  );

  const handlePageChange = useCallback(
    (next: number) => {
      setPageState({ owner: ownerParam, page: next });
      deferredListRef.current = null;
    },
    [ownerParam],
  );

  const handleClearOwnerFilter = useCallback(() => {
    setPageState({ owner: undefined, page: 1 });
    deferredListRef.current = null;
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete('owner');
        next.delete('session');
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  const handleSelect = useCallback(
    (kind: 'task' | 'watch', id: string) => {
      const scroller = findScrollParent(rootRef.current);
      if (scroller) {
        savedScrollTopRef.current = scroller.scrollTop;
        if (window.innerWidth < 1024) scroller.scrollTop = 0;
      }
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.delete('task');
        next.delete('watch');
        next.delete('definition');
        next.set(kind, id);
        return next;
      });
    },
    [setSearchParams],
  );

  const handleBack = useCallback(() => {
    shouldRestoreScrollRef.current = true;
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete('task');
        next.delete('watch');
        next.delete('definition');
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  const handleTogglePause = useCallback(async () => {
    if (!openedItem || !openedKind || mutating || !canEdit) return;
    const currentGroup = openedWaitGroup(openedItem, openedKind);
    if (currentGroup === 'finished') return;
    const isPaused =
      currentGroup === 'paused' ||
      (currentGroup === 'problem' && openedItem.enabled === false);
    const nextEnabled = isPaused;
    const itemKey = waitSelectionKey(openedKind, openedItem.id);
    setMutating(true);
    setActionErrorState({ key: itemKey, value: null });
    setRunNowFeedbackState({ key: itemKey, value: null });
    try {
      if (openedKind === 'task') {
        await api.setHarnessTaskEnabled(openedItem.id, nextEnabled);
      } else {
        await api.setHarnessWatchEnabled(openedItem.id, nextEnabled);
      }
      await Promise.all([
        fetchOpened({ kind: openedKind, id: openedItem.id }),
        fetchList({ background: false }),
      ]);
    } catch (err) {
      setActionErrorState({ key: itemKey, value: errorMessage(err) ?? String(err) });
    } finally {
      setMutating(false);
    }
  }, [api, canEdit, fetchList, fetchOpened, mutating, openedItem, openedKind]);

  const handleRunNow = useCallback(async () => {
    if (!openedItem || openedKind !== 'task' || !canEdit) return;
    const itemKey = waitSelectionKey('task', openedItem.id);
    if (runningNowKeyRef.current === itemKey) return;
    runningNowKeyRef.current = itemKey;
    setRunningNowState({ key: itemKey, value: true });
    setRunNowFeedbackState({ key: itemKey, value: null });
    setActionErrorState({ key: itemKey, value: null });
    try {
      const result = await api.runHarnessTaskNow(openedItem.id);
      setRunNowFeedbackState({
        key: itemKey,
        value: {
          kind: result.queued ? 'queued' : 'started',
          runId: result.run?.id,
        },
      });
      await Promise.all([
        fetchOpened({ kind: 'task', id: openedItem.id }),
        fetchList({ background: false }),
      ]);
    } catch (err) {
      setRunNowFeedbackState({
        key: itemKey,
        value: {
          kind: 'error',
          message: errorMessage(err) ?? t('waits.action.runFailed'),
        },
      });
    } finally {
      if (runningNowKeyRef.current === itemKey) {
        runningNowKeyRef.current = null;
      }
      setRunningNowState({ key: itemKey, value: false });
    }
  }, [api, canEdit, fetchList, fetchOpened, openedItem, openedKind, t]);

  const handleDelete = useCallback(async () => {
    if (!openedItem || !openedKind || mutating || !canEdit) return;
    const itemKey = waitSelectionKey(openedKind, openedItem.id);
    setMutating(true);
    setActionErrorState({ key: itemKey, value: null });
    try {
      if (openedKind === 'task') {
        await api.deleteHarnessTask(openedItem.id);
      } else {
        await api.deleteHarnessWatch(openedItem.id);
      }
      const stepBackPage = waits.length === 1 && page > 1;
      shouldRestoreScrollRef.current = true;
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.delete('task');
          next.delete('watch');
          next.delete('definition');
          return next;
        },
        { replace: true },
      );
      if (stepBackPage) {
        setPageState({ owner: ownerParam, page: Math.max(1, page - 1) });
      } else {
        await fetchList({ background: false });
      }
    } catch (err) {
      setActionErrorState({ key: itemKey, value: errorMessage(err) ?? String(err) });
    } finally {
      setMutating(false);
    }
  }, [api, canEdit, fetchList, mutating, openedItem, openedKind, ownerParam, page, setSearchParams, waits.length]);

  const hasMore = serverHasMore ?? page * PAGE_LIMIT < total;
  const detailNode = selection ? (
    <WaitOpenView
      key={selectionKey ?? undefined}
      model={openedModel}
      loading={detailLoading}
      runsLoading={runsLoading}
      error={detailError}
      onRetry={() => void fetchOpened(selection)}
      onBack={handleBack}
      backMobileOnly
      canEdit={canEdit}
      mutating={mutating}
      runningNow={runningNow}
      runNowFeedback={runNowFeedback}
      actionError={actionError}
      onTogglePause={handleTogglePause}
      onRunNow={handleRunNow}
      onDelete={handleDelete}
    />
  ) : null;

  return (
    <div ref={rootRef} className="w-full">
      <WaitsPageView
        rows={rowModels}
        counts={counts}
        group={group}
        onGroupChange={handleGroupChange}
        search={search}
        onSearchChange={handleSearchChange}
        ownerFilterLabel={ownerFilterLabel}
        onClearOwnerFilter={ownerParam ? handleClearOwnerFilter : undefined}
        initialLoading={!hasLoadedList}
        error={listError}
        onRetry={() => void fetchList({ background: false })}
        page={page}
        hasMore={hasMore}
        onPageChange={handlePageChange}
        selectedKey={selectionKey}
        onSelect={handleSelect}
        detail={detailNode}
        onOpenCreate={canCreate ? () => setCreateOpen(true) : undefined}
        runsTo="/harness?tab=runs"
        bannerEnabled={bannerEnabled}
        bannerPending={bannerPending}
        canManageBanner={canManageBanner}
        onToggleBanner={onToggleBanner}
        onListPointerEnter={onListPointerEnter}
        onListPointerLeave={onListPointerLeave}
        onListPointerDown={onListPointerDown}
        onListPointerUp={onListPointerUp}
      />
      {createOpen ? (
        <CreateViaChatDialog kind="task" chooseKind onClose={() => setCreateOpen(false)} />
      ) : null}
    </div>
  );
}
