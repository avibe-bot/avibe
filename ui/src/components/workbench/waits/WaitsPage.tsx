import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate, useSearchParams } from 'react-router-dom';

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
import { useToast } from '../../../context/ToastContext';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import type { Bot } from '@/lib/bots';
import { errorMessage } from '@/lib/errorMessage';
import { appShellIntersectionRoot } from '@/lib/mobileProjectsListMemory';
import { useKnownEffortMenus } from '../../../lib/modelLabelMemory';
import { useLatestRef } from '../../../lib/useLatestRef';
import { useVisibleNow } from '../../../lib/useVisibleNow';
import { CreateViaChatDialog } from '../CreateViaChatDialog';
import { loadHarnessAgentCatalog } from '../harnessAgents';
import {
  DEFAULT_WAIT_GROUP,
  EXCLUDED_RECENT_RUN_TYPES,
  dedupeWaitsRows,
  formatOpenedWait,
  formatWaitRow,
  isConsumedOneShot,
  mergeWaitsPages,
  openedWaitGroup,
  waitSelectionKey,
  type WaitKey,
  type WaitRowViewModel,
} from './waitsModel';
import { contactCardPath } from '../contacts/contactsModel';
import { WaitOpenView, type WaitRunNowFeedback } from './WaitOpenView';
import { WaitsPageView } from './WaitsPageView';

const PAGE_LIMIT = 30;
const SEARCH_DEBOUNCE_MS = 300;
const EVENT_COALESCE_MS = 250;
const EVENT_MIN_INTERVAL_MS = 5000;
const POINTER_IDLE_RELEASE_MS = 3000;
const CLICK_SAFE_RELEASE_MS = 120;

const EMPTY_COUNTS: HarnessWaitCounts = {
  waiting: 0,
  problem: 0,
  paused: 0,
  finished: 0,
};

const SETTLED_RUN_STATUSES = new Set(['succeeded', 'failed', 'canceled']);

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

function validateWaitsResult(result: HarnessWaitsResult | null | undefined): HarnessWaitsResult {
  if (!result || result.ok !== true || !Array.isArray(result.waits)) {
    throw new Error('Invalid waits response');
  }
  return result;
}

function normalizeCounts(counts: HarnessWaitCounts | null | undefined): HarnessWaitCounts {
  return {
    waiting: counts?.waiting ?? 0,
    problem: counts?.problem ?? 0,
    paused: counts?.paused ?? 0,
    finished: counts?.finished ?? 0,
  };
}

function resultHasMore(result: HarnessWaitsResult, pageNumber: number): boolean {
  if (typeof result.has_more === 'boolean') return result.has_more;
  const total = typeof result.total === 'number' ? result.total : 0;
  return pageNumber * PAGE_LIMIT < total;
}

type ListSnapshot = {
  scopeKey: string;
  group: HarnessWaitGroup;
  waits: HarnessWaitRow[];
  loadedPages: number;
  hasMore: boolean;
  /** Value of `appendSeqRef` when this snapshot's fetch started (distinguishes legitimate shrinkage from stale refresh vs append). */
  appendSeq: number;
};

type OpenedDetailState = {
  key: string;
  item: HarnessTask | HarnessWatch | null;
  kind: 'task' | 'watch' | null;
  runs: HarnessRun[];
  detailLoaded: boolean;
  runsLoaded: boolean;
  error: string | null;
  runsError: string | null;
};

type ScopedValue<T> = {
  key: string | null;
  value: T;
};

/**
 * Capability gate: viewers without `can_use_agents` see nothing and send zero requests.
 */
export function WaitsPage() {
  const { capabilities } = useInstanceAuthorization();
  if (!capabilities.can_use_agents) return null;
  return <WaitsPageContent />;
}

function WaitsPageContent() {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const { showToast } = useToast();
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

  // Atomic list snapshot: `group` stays bound to the rows it came with so switching
  // tabs never relabels old rows before the new group's answer arrives.
  const [listData, setListData] = useState<ListSnapshot | null>(null);
  const [counts, setCounts] = useState<HarnessWaitCounts>(EMPTY_COUNTS);
  const [firstAttemptSettled, setFirstAttemptSettled] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);

  const [openedState, setOpenedState] = useState<OpenedDetailState | null>(null);
  const activeOpened = openedState && openedState.key === selectionKey ? openedState : null;
  const openedItem = activeOpened?.item ?? null;
  const openedKind = activeOpened?.kind ?? null;
  const openedRuns = useMemo(() => activeOpened?.runs ?? [], [activeOpened]);
  const detailLoading = Boolean(selectionKey && !activeOpened?.detailLoaded);
  const runsLoading = Boolean(selectionKey && !activeOpened?.runsLoaded);
  const detailError = activeOpened?.error ?? null;
  const runsError = activeOpened?.runsError ?? null;

  // The Tasks and Watches whose change is out (`task:<id>`). The ref answers a second press in the same moment.
  const mutatingKeysRef = useRef(new Set<string>());
  const [mutatingKeys, setMutatingKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [rowToDelete, setRowToDelete] = useState<WaitRowViewModel | null>(null);
  // Per-task in-flight run-now keys so switching A -> B -> A keeps A held until A settles.
  const [runningNowKeys, setRunningNowKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [runNowFeedbackByKey, setRunNowFeedbackByKey] = useState<Record<string, WaitRunNowFeedback>>({});
  const [actionErrorState, setActionErrorState] = useState<ScopedValue<string | null>>({
    key: null,
    value: null,
  });
  const runningNow = Boolean(selectionKey && runningNowKeys.has(selectionKey));
  const runNowFeedback = selectionKey ? (runNowFeedbackByKey[selectionKey] ?? null) : null;
  const actionError = actionErrorState.key === selectionKey ? actionErrorState.value : null;

  const [agentsByName, setAgentsByName] = useState<Record<string, VibeAgentBrief>>({});
  const [createOpen, setCreateOpen] = useState(false);

  const [bannerEnabled, setBannerEnabled] = useState(true);
  const [bannerPending, setBannerPending] = useState(false);

  // Refs for scroll/focus restoration, coalesced throttling, pointer hold, and pagination.
  const rootRef = useRef<HTMLDivElement | null>(null);
  const loadMoreSentinelRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);
  const openedFromListRef = useRef(false);
  const prevSelectionKeyRef = useRef<string | null>(selectionKey);

  const listSeqRef = useRef(0);
  const appendSeqRef = useRef(0);
  const inFlightRefreshCountRef = useRef(0);
  const listPendingBackgroundRef = useRef(false);
  const lastEventRefreshAtRef = useRef(0);
  const loadedPagesRef = useRef(1);
  const loadingMoreRef = useRef(false);
  const autoPagingRef = useRef({ paused: false });
  const detailSeqRef = useRef(0);
  const runningNowKeysRef = useRef<Set<string>>(new Set());

  const pointerInsideRef = useRef(false);
  const pointerDownRef = useRef(false);
  const pointerIdleTimerRef = useRef<number | null>(null);
  const clickReleaseTimerRef = useRef<number | null>(null);
  const deferredRowsRef = useRef<ListSnapshot | null>(null);
  const coalesceTimerRef = useRef<number | null>(null);
  const pendingIncludeOpenedRef = useRef(false);

  const scopeKey = `${group}\0${ownerParam ?? ''}\0${debouncedSearch}`;
  const scopeKeyRef = useLatestRef(scopeKey);
  const groupRef = useLatestRef(group);
  const ownerParamRef = useLatestRef(ownerParam);
  const debouncedSearchRef = useLatestRef(debouncedSearch);
  const listDataRef = useLatestRef(listData);
  const selectionRef = useLatestRef(selection);

  // Debounce search input (~300ms after the user stops typing).
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSearch(search.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [search]);

  // Restore scroll position and focus on phone whenever returning from an opened item
  // (works identically for both the Back button and system Back / swipe).
  useLayoutEffect(() => {
    const previousKey = prevSelectionKeyRef.current;
    prevSelectionKeyRef.current = selectionKey;
    if (previousKey !== null && selectionKey === null) {
      openedFromListRef.current = false;
      const scroller = appShellIntersectionRoot() ?? document.scrollingElement;
      if (scroller) scroller.scrollTop = savedScrollTopRef.current;
      if (window.innerWidth < 1024 && rootRef.current) {
        const escaped = previousKey.replace(/"/g, '\\"');
        const rowButton = rootRef.current.querySelector<HTMLElement>(`[data-wait-row="${escaped}"]`);
        rowButton?.focus({ preventScroll: true });
      }
    }
  }, [selectionKey]);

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

  const isRowsHeld = useCallback(
    () => pointerInsideRef.current || pointerDownRef.current,
    [],
  );

  const clearReleaseTimers = useCallback(() => {
    if (pointerIdleTimerRef.current !== null) {
      window.clearTimeout(pointerIdleTimerRef.current);
      pointerIdleTimerRef.current = null;
    }
    if (clickReleaseTimerRef.current !== null) {
      window.clearTimeout(clickReleaseTimerRef.current);
      clickReleaseTimerRef.current = null;
    }
  }, []);

  const flushDeferredRowsNow = useCallback(() => {
    if (isRowsHeld()) return;
    const pending = deferredRowsRef.current;
    if (!pending) return;
    deferredRowsRef.current = null;
    if (pending.scopeKey !== scopeKeyRef.current) return;
    // Discard only if a page append actually happened after this refresh started;
    // legitimate page shrinkage (deleted/finished/paused rows) is applied normally.
    if (pending.appendSeq !== appendSeqRef.current) {
      return;
    }
    loadedPagesRef.current = pending.loadedPages;
    setListData(pending);
    setListError(null);
  }, [isRowsHeld, scopeKeyRef]);

  const scheduleClickSafeFlush = useCallback(() => {
    if (clickReleaseTimerRef.current !== null) {
      window.clearTimeout(clickReleaseTimerRef.current);
    }
    // Wait a moment after pointer-up/leave so a tap's click hits the row pressed before rows move.
    clickReleaseTimerRef.current = window.setTimeout(() => {
      clickReleaseTimerRef.current = null;
      flushDeferredRowsNow();
    }, CLICK_SAFE_RELEASE_MS);
  }, [flushDeferredRowsNow]);

  const armPointerIdleRelease = useCallback(() => {
    if (pointerIdleTimerRef.current !== null) {
      window.clearTimeout(pointerIdleTimerRef.current);
    }
    pointerIdleTimerRef.current = window.setTimeout(() => {
      pointerIdleTimerRef.current = null;
      if (!pointerDownRef.current) {
        pointerInsideRef.current = false;
        flushDeferredRowsNow();
      }
    }, POINTER_IDLE_RELEASE_MS);
  }, [flushDeferredRowsNow]);

  const onListPointerEnter = useCallback(() => {
    if (clickReleaseTimerRef.current !== null) {
      window.clearTimeout(clickReleaseTimerRef.current);
      clickReleaseTimerRef.current = null;
    }
    pointerInsideRef.current = true;
    armPointerIdleRelease();
  }, [armPointerIdleRelease]);

  const onListPointerMove = useCallback(() => {
    if (clickReleaseTimerRef.current !== null) {
      window.clearTimeout(clickReleaseTimerRef.current);
      clickReleaseTimerRef.current = null;
    }
    // Re-arm the row hold when pointer movement resumes inside the list after idle release.
    pointerInsideRef.current = true;
    armPointerIdleRelease();
  }, [armPointerIdleRelease]);

  const onListPointerLeave = useCallback(() => {
    pointerInsideRef.current = false;
    if (pointerIdleTimerRef.current !== null) {
      window.clearTimeout(pointerIdleTimerRef.current);
      pointerIdleTimerRef.current = null;
    }
    if (!pointerDownRef.current) {
      scheduleClickSafeFlush();
    }
  }, [scheduleClickSafeFlush]);

  const onListPointerDown = useCallback(() => {
    if (clickReleaseTimerRef.current !== null) {
      window.clearTimeout(clickReleaseTimerRef.current);
      clickReleaseTimerRef.current = null;
    }
    pointerDownRef.current = true;
  }, []);

  const onListPointerUp = useCallback(() => {
    if (!pointerDownRef.current) return;
    pointerDownRef.current = false;
    if (!pointerInsideRef.current) {
      scheduleClickSafeFlush();
    } else {
      armPointerIdleRelease();
    }
  }, [armPointerIdleRelease, scheduleClickSafeFlush]);

  // Global release listeners so dragging outside the list never leaves pointerDownRef stuck.
  useEffect(() => {
    const releaseOutside = () => {
      if (!pointerDownRef.current) return;
      pointerDownRef.current = false;
      if (!pointerInsideRef.current) {
        scheduleClickSafeFlush();
      } else {
        armPointerIdleRelease();
      }
    };
    window.addEventListener('pointerup', releaseOutside);
    window.addEventListener('pointercancel', releaseOutside);
    window.addEventListener('blur', releaseOutside);
    return () => {
      window.removeEventListener('pointerup', releaseOutside);
      window.removeEventListener('pointercancel', releaseOutside);
      window.removeEventListener('blur', releaseOutside);
      clearReleaseTimers();
    };
  }, [armPointerIdleRelease, clearReleaseTimers, scheduleClickSafeFlush]);

  const fetchListRef = useRef<(opts?: { background?: boolean; forceApply?: boolean; resetPages?: boolean }) => Promise<void>>(
    async () => {},
  );
  const scheduleCoalescedRefreshRef = useRef<(includeOpened: boolean) => void>(() => {});

  const fetchList = useCallback(
    (opts?: { background?: boolean; forceApply?: boolean; resetPages?: boolean }): Promise<void> => {
      const background = opts?.background === true;
      const forceApply = opts?.forceApply === true;
      const resetPages = opts?.resetPages === true;
      const reqGroup = groupRef.current;
      const reqOwner = ownerParamRef.current;
      const reqQuery = debouncedSearchRef.current;
      const reqScope = `${reqGroup}\0${reqOwner ?? ''}\0${reqQuery}`;

      if (resetPages) {
        loadedPagesRef.current = 1;
        autoPagingRef.current.paused = false;
        loadingMoreRef.current = false;
      }

      const pagesToRead = resetPages ? 1 : Math.max(1, loadedPagesRef.current);
      const reqAppendSeq = appendSeqRef.current;
      const seq = listSeqRef.current + 1;
      listSeqRef.current = seq;
      inFlightRefreshCountRef.current += 1;
      lastEventRefreshAtRef.current = Date.now();
      if (!background || forceApply) {
        deferredRowsRef.current = null;
      }

      const pageNumbers = Array.from({ length: pagesToRead }, (_, i) => i + 1);
      return Promise.all(
        pageNumbers.map((pageNumber) =>
          api
            .listHarnessWaits(
              {
                group: reqGroup,
                owner: reqOwner,
                q: reqQuery || undefined,
                page: pageNumber,
                limit: PAGE_LIMIT,
              },
              { handleError: false, cache: false },
            )
            .then(validateWaitsResult),
        ),
      )
        .then(
          (pages) => {
            if (listSeqRef.current !== seq || scopeKeyRef.current !== reqScope) return;
            const lastResult = pages[pages.length - 1];
            const nextCounts = normalizeCounts(lastResult.counts);
            // Counts always update immediately so 出了问题 never stays stale while rows are held.
            setCounts(nextCounts);

            const combinedRows = dedupeWaitsRows(pages.flatMap((p) => p.waits));
            let effectivePages = 1;
            let lastNonEmpty = pages[0];
            for (let i = 0; i < pages.length; i += 1) {
              if (pages[i].waits.length > 0) {
                effectivePages = i + 1;
                lastNonEmpty = pages[i];
              }
            }
            const nextHasMore =
              pages.length > 1 && lastResult.waits.length === 0
                ? false
                : resultHasMore(lastNonEmpty, effectivePages);

            const snapshot: ListSnapshot = {
              scopeKey: reqScope,
              group: reqGroup,
              waits: combinedRows,
              loadedPages: effectivePages,
              hasMore: nextHasMore,
              appendSeq: reqAppendSeq,
            };

            setFirstAttemptSettled(true);
            setLoadingMore(false);
            if (background && !forceApply && isRowsHeld()) {
              deferredRowsRef.current = snapshot;
              return;
            }
            loadedPagesRef.current = effectivePages;
            setListData(snapshot);
            setListError(null);
          },
          () => {
            if (listSeqRef.current !== seq || scopeKeyRef.current !== reqScope) return;
            setFirstAttemptSettled(true);
            setLoadingMore(false);
            const hasPrior = listDataRef.current !== null;
            setListError(t(hasPrior ? 'waits.loadError' : 'waits.loadErrorInitial'));
          },
        )
        .finally(() => {
          inFlightRefreshCountRef.current = Math.max(0, inFlightRefreshCountRef.current - 1);
          if (inFlightRefreshCountRef.current === 0 && listPendingBackgroundRef.current) {
            listPendingBackgroundRef.current = false;
            if (document.visibilityState !== 'hidden') {
              scheduleCoalescedRefreshRef.current(false);
            }
          }
        });
    },
    [api, debouncedSearchRef, groupRef, isRowsHeld, listDataRef, ownerParamRef, scopeKeyRef, t],
  );

  useLayoutEffect(() => {
    fetchListRef.current = fetchList;
  }, [fetchList]);

  // Fetch page 1 on open and whenever group, owner filter, or debounced search changes.
  useEffect(() => {
    void fetchListRef.current({ background: false, forceApply: true, resetPages: true });
  }, [scopeKey]);

  // Load the next page and append below existing rows (deduped by id with newer words).
  const triggerLoadMore = useCallback(
    (source: 'auto' | 'manual') => {
      const current = listDataRef.current;
      if (!current || !current.hasMore || loadingMoreRef.current) return;
      if (source === 'auto' && autoPagingRef.current.paused) return;

      const reqGroup = groupRef.current;
      const reqOwner = ownerParamRef.current;
      const reqQuery = debouncedSearchRef.current;
      const reqScope = `${reqGroup}\0${reqOwner ?? ''}\0${reqQuery}`;
      if (current.scopeKey !== reqScope) return;

      const nextPage = current.loadedPages + 1;
      const prevRowCount = current.waits.length;
      loadingMoreRef.current = true;
      autoPagingRef.current.paused = false;
      setLoadingMore(true);

      void api
        .listHarnessWaits(
          {
            group: reqGroup,
            owner: reqOwner,
            q: reqQuery || undefined,
            page: nextPage,
            limit: PAGE_LIMIT,
          },
          { handleError: false, cache: false },
        )
        .then(validateWaitsResult)
        .then(
          (result) => {
            if (scopeKeyRef.current !== reqScope) return;
            // Invalidate any earlier in-flight or deferred refresh covering fewer pages
            // so it cannot overwrite the newly appended page and shrink loadedPagesRef.
            appendSeqRef.current += 1;
            const nextAppendSeq = appendSeqRef.current;
            listSeqRef.current += 1;
            deferredRowsRef.current = null;
            setCounts(normalizeCounts(result.counts));
            const nextHasMore = resultHasMore(result, nextPage);
            setListData((prev) => {
              if (!prev || prev.scopeKey !== reqScope) return prev;
              const merged = mergeWaitsPages(prev.waits, result.waits);
              if (source === 'auto' && nextHasMore && merged.length <= prevRowCount) {
                autoPagingRef.current.paused = true;
              }
              loadedPagesRef.current = nextPage;
              return {
                ...prev,
                waits: merged,
                loadedPages: nextPage,
                hasMore: nextHasMore,
                appendSeq: nextAppendSeq,
              };
            });
          },
          () => {
            // Failed next page: leave existing rows and error state untouched; pause auto-paging
            // so the button stays visible and works again on click.
            if (scopeKeyRef.current !== reqScope) return;
            autoPagingRef.current.paused = true;
          },
        )
        .finally(() => {
          loadingMoreRef.current = false;
          setLoadingMore(false);
        });
    },
    [api, debouncedSearchRef, groupRef, listDataRef, ownerParamRef, scopeKeyRef],
  );

  // Auto-load near the end of the list, matching TopicsPlacePage.
  const hasMoreForObserver = Boolean(listData && listData.scopeKey === scopeKey && listData.hasMore);
  useEffect(() => {
    const sentinel = loadMoreSentinelRef.current;
    if (!sentinel || !hasMoreForObserver || loadingMore) return;
    if (typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          triggerLoadMore('auto');
        }
      },
      { root: appShellIntersectionRoot(), rootMargin: '200px 0px' },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMoreForObserver, loadingMore, triggerLoadMore]);

  // Fetch the opened Task or Watch and its last 5 runs (excluding watch_runtime & task_escalation).
  const fetchOpened = useCallback(
    async (target: WaitKey) => {
      const targetKey = waitSelectionKey(target.kind, target.id);
      const seq = detailSeqRef.current + 1;
      detailSeqRef.current = seq;

      const itemPromise =
        target.kind === 'task'
          ? api.getHarnessTask(target.id, { handleError: false }).then((r) => {
              if (!r || r.ok !== true || !r.task) throw new Error('Invalid task response');
              return r.task;
            })
          : api.getHarnessWatch(target.id, { handleError: false }).then((r) => {
              if (!r || r.ok !== true || !r.watch) throw new Error('Invalid watch response');
              return r.watch;
            });
      const runsPromise = api
        .listHarnessRuns(
          {
            definitionId: target.id,
            limit: 5,
            excludeRunType: [...EXCLUDED_RECENT_RUN_TYPES],
          },
          { handleError: false },
        )
        .then((r) => {
          if (!r || !Array.isArray(r.runs) || (r as { ok?: boolean }).ok === false) {
            throw new Error('Invalid runs response');
          }
          return r.runs;
        });

      const [itemResult, runsResult] = await Promise.allSettled([itemPromise, runsPromise]);
      // Scope strictly to both the latest request and the currently selected item.
      if (
        detailSeqRef.current !== seq ||
        selectionRef.current?.kind !== target.kind ||
        selectionRef.current?.id !== target.id
      ) {
        return;
      }

      if (runsResult.status === 'fulfilled') {
        const fetchedRuns = runsResult.value;
        setRunNowFeedbackByKey((prev) => {
          const feedback = prev[targetKey];
          if (!feedback || feedback.kind === 'error' || !feedback.runId) return prev;
          const settled = fetchedRuns.some(
            (run) => run.id === feedback.runId && SETTLED_RUN_STATUSES.has(run.status),
          );
          if (!settled) return prev;
          const next = { ...prev };
          delete next[targetKey];
          return next;
        });
      }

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
        const nextRunsError =
          runsResult.status === 'fulfilled' ? null : t('waits.open.runsLoadError');
        return {
          key: targetKey,
          item: nextItem,
          kind: nextKind,
          runs: nextRuns,
          detailLoaded: true,
          runsLoaded: true,
          error: nextError,
          runsError: nextRunsError,
        };
      });
    },
    [api, selectionRef, t],
  );

  const fetchOpenedRef = useLatestRef(fetchOpened);

  useEffect(() => {
    if (!selection) return;
    void fetchOpened(selection);
  }, [selection, fetchOpened]);

  const scheduleCoalescedRefresh = useCallback(
    (includeOpened: boolean) => {
      if (document.visibilityState === 'hidden') return;
      // Accumulate detail refresh requirement across coalesced calls so an arriving event
      // upgrades a pending list-only trailing refresh to also refresh the opened item.
      if (includeOpened) pendingIncludeOpenedRef.current = true;
      if (coalesceTimerRef.current !== null) return;
      // Clamp backward clock jumps (e.g. NTP step) so the wait is never negative
      // and never exceeds EVENT_MIN_INTERVAL_MS.
      const elapsed = Math.max(0, Date.now() - lastEventRefreshAtRef.current);
      const delay = Math.min(
        EVENT_MIN_INTERVAL_MS,
        Math.max(EVENT_COALESCE_MS, EVENT_MIN_INTERVAL_MS - elapsed),
      );
      coalesceTimerRef.current = window.setTimeout(() => {
        coalesceTimerRef.current = null;
        const shouldRefreshOpened = pendingIncludeOpenedRef.current;
        pendingIncludeOpenedRef.current = false;
        if (document.visibilityState === 'hidden') return;
        lastEventRefreshAtRef.current = Date.now();
        if (inFlightRefreshCountRef.current > 0) {
          listPendingBackgroundRef.current = true;
        } else {
          void fetchListRef.current({ background: true });
        }
        if (selectionRef.current && shouldRefreshOpened) {
          void fetchOpenedRef.current(selectionRef.current);
        }
      }, delay);
    },
    [fetchOpenedRef, selectionRef],
  );

  useLayoutEffect(() => {
    scheduleCoalescedRefreshRef.current = scheduleCoalescedRefresh;
  }, [scheduleCoalescedRefresh]);

  // Subscribe to definitions.updated, runs.updated (even with nothing open), and onConnected.
  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      onDefinitionsUpdated: () => {
        scheduleCoalescedRefresh(true);
      },
      onRunsUpdated: (data) => {
        // Ordinary Agent turns carry `run_id` without `definition_id` and never change
        // Tasks or Watches. Bare frames (no `run_id`, e.g. Member refetch signals or
        // session-archive cancellations) still refresh.
        if (data?.run_id && !data.definition_id) return;
        scheduleCoalescedRefresh(true);
      },
      onConnected: () => {
        if (document.visibilityState === 'hidden') return;
        if (coalesceTimerRef.current !== null) {
          window.clearTimeout(coalesceTimerRef.current);
          coalesceTimerRef.current = null;
        }
        void fetchListRef.current({ background: true });
        if (selectionRef.current) {
          void fetchOpenedRef.current(selectionRef.current);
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
  }, [api, fetchOpenedRef, scheduleCoalescedRefresh, selectionRef]);

  // Refresh when the page comes back to the front; release any pointer hold and re-read loaded pages.
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return;
      pointerInsideRef.current = false;
      pointerDownRef.current = false;
      clearReleaseTimers();
      if (coalesceTimerRef.current !== null) {
        window.clearTimeout(coalesceTimerRef.current);
        coalesceTimerRef.current = null;
      }
      void fetchListRef.current({ background: true, forceApply: true });
      if (selectionRef.current) {
        void fetchOpenedRef.current(selectionRef.current);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [clearReleaseTimers, fetchOpenedRef, selectionRef]);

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

  const waits = useMemo(() => listData?.waits ?? [], [listData]);
  const rowsGroup = listData?.group ?? group;

  const rowModels = useMemo(
    () =>
      waits.map((row) =>
        formatWaitRow(row, {
          group: rowsGroup,
          botsByHandle,
          mainDefaultName,
          t,
          now,
        }),
      ),
    [waits, rowsGroup, botsByHandle, mainDefaultName, t, now],
  );

  // Opened from a partner's card, the page is that partner's: the way back leads to the card.
  const ownerBot = ownerParam ? botsBySessionId.get(ownerParam) : undefined;
  const ownerFilterLabel = useMemo(() => {
    if (!ownerParam) return null;
    if (ownerBot) return displayName(ownerBot);
    const matchingRow = waits.find((row) => row.owner?.session_id === ownerParam);
    if (matchingRow?.owner?.title) return matchingRow.owner.title;
    return ownerParam;
  }, [ownerParam, ownerBot, displayName, waits]);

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

  const handleGroupChange = useCallback((next: HarnessWaitGroup) => {
    deferredRowsRef.current = null;
    setGroup(next);
  }, []);

  const handleSearchChange = useCallback((next: string) => {
    deferredRowsRef.current = null;
    setSearch(next);
  }, []);

  const handleClearOwnerFilter = useCallback(() => {
    deferredRowsRef.current = null;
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
      const scroller = appShellIntersectionRoot() ?? document.scrollingElement;
      if (scroller) {
        savedScrollTopRef.current = scroller.scrollTop;
        if (window.innerWidth < 1024) scroller.scrollTop = 0;
      }
      openedFromListRef.current = true;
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
    if (openedFromListRef.current) {
      openedFromListRef.current = false;
      navigate(-1);
      return;
    }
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
  }, [navigate, setSearchParams]);

  /** One change at a time for each of them; false when one is out already. */
  const beginWaitChange = useCallback((itemKey: string): boolean => {
    if (mutatingKeysRef.current.has(itemKey)) return false;
    mutatingKeysRef.current.add(itemKey);
    setMutatingKeys(new Set(mutatingKeysRef.current));
    setActionErrorState({ key: itemKey, value: null });
    return true;
  }, []);
  const failWaitChange = useCallback((itemKey: string, err: unknown) => {
    const text = errorMessage(err) ?? String(err);
    setActionErrorState({ key: itemKey, value: text });
    // What the server refuses is said in a toast by the request itself; that it was not reached, by nobody.
    if (!(err instanceof ApiError)) showToast(text, 'error');
  }, [showToast]);
  const endWaitChange = useCallback((itemKey: string) => {
    mutatingKeysRef.current.delete(itemKey);
    setMutatingKeys(new Set(mutatingKeysRef.current));
  }, []);

  const setWaitEnabled = useCallback(async (target: WaitKey, nextEnabled: boolean) => {
    const itemKey = waitSelectionKey(target.kind, target.id);
    if (!beginWaitChange(itemKey)) return;
    setRunNowFeedbackByKey((prev) => {
      if (!(itemKey in prev)) return prev;
      const next = { ...prev };
      delete next[itemKey];
      return next;
    });
    try {
      if (target.kind === 'task') {
        await api.setHarnessTaskEnabled(target.id, nextEnabled);
      } else {
        await api.setHarnessWatchEnabled(target.id, nextEnabled);
      }
      const refreshes: Promise<void>[] = [fetchListRef.current({ background: false, forceApply: true })];
      if (selectionRef.current?.kind === target.kind && selectionRef.current?.id === target.id) {
        refreshes.push(fetchOpenedRef.current(target));
      }
      await Promise.all(refreshes);
    } catch (err) {
      failWaitChange(itemKey, err);
    } finally {
      endWaitChange(itemKey);
    }
  }, [api, beginWaitChange, endWaitChange, failWaitChange, fetchOpenedRef, selectionRef]);

  const handleTogglePause = useCallback(async () => {
    if (!openedItem || !openedKind || !canEdit) return;
    const currentGroup = openedWaitGroup(openedItem, openedKind);
    if (currentGroup === 'finished') return;
    if (openedKind === 'watch' && openedItem.lifecycle_state === 'running') return;
    if (isConsumedOneShot(openedItem, openedKind)) return;
    const isPaused =
      currentGroup === 'paused' ||
      (openedKind === 'task' && openedItem.enabled === false) ||
      (currentGroup === 'problem' && openedItem.enabled === false);
    await setWaitEnabled({ kind: openedKind, id: openedItem.id }, isPaused);
  }, [canEdit, openedItem, openedKind, setWaitEnabled]);

  const handleRunNow = useCallback(async () => {
    if (!openedItem || openedKind !== 'task' || !canEdit) return;
    const target: WaitKey = { kind: 'task', id: openedItem.id };
    const itemKey = waitSelectionKey('task', target.id);
    if (runningNowKeysRef.current.has(itemKey)) return;
    runningNowKeysRef.current.add(itemKey);
    setRunningNowKeys(new Set(runningNowKeysRef.current));
    setRunNowFeedbackByKey((prev) => {
      if (!(itemKey in prev)) return prev;
      const next = { ...prev };
      delete next[itemKey];
      return next;
    });
    setActionErrorState({ key: itemKey, value: null });
    try {
      const result = await api.runHarnessTaskNow(target.id);
      setRunNowFeedbackByKey((prev) => ({
        ...prev,
        [itemKey]: {
          kind: result.queued ? 'queued' : 'started',
          runId: result.run?.id,
        },
      }));
      const refreshes: Promise<void>[] = [fetchListRef.current({ background: false, forceApply: true })];
      if (selectionRef.current?.kind === target.kind && selectionRef.current?.id === target.id) {
        refreshes.push(fetchOpenedRef.current(target));
      }
      await Promise.all(refreshes);
    } catch (err) {
      setRunNowFeedbackByKey((prev) => ({
        ...prev,
        [itemKey]: {
          kind: 'error',
          message: errorMessage(err) ?? t('waits.action.runFailed'),
        },
      }));
    } finally {
      runningNowKeysRef.current.delete(itemKey);
      setRunningNowKeys(new Set(runningNowKeysRef.current));
    }
  }, [api, canEdit, fetchOpenedRef, openedItem, openedKind, selectionRef, t]);

  const deleteWait = useCallback(async (target: WaitKey) => {
    const itemKey = waitSelectionKey(target.kind, target.id);
    if (!beginWaitChange(itemKey)) return;
    try {
      if (target.kind === 'task') {
        await api.deleteHarnessTask(target.id);
      } else {
        await api.deleteHarnessWatch(target.id);
      }
      if (selectionRef.current?.kind === target.kind && selectionRef.current?.id === target.id) {
        // On the computer the step before may be another one, deleted since: there the column just closes.
        const oneLevelDown = window.innerWidth < 1024 && openedFromListRef.current;
        openedFromListRef.current = false;
        if (oneLevelDown) {
          navigate(-1);
        } else {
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
        }
      }
      await fetchListRef.current({ background: false, forceApply: true });
    } catch (err) {
      failWaitChange(itemKey, err);
    } finally {
      endWaitChange(itemKey);
    }
  }, [api, beginWaitChange, endWaitChange, failWaitChange, navigate, selectionRef, setSearchParams]);

  const handleDelete = useCallback(async () => {
    if (!openedItem || !openedKind || !canEdit) return;
    await deleteWait({ kind: openedKind, id: openedItem.id });
  }, [canEdit, deleteWait, openedItem, openedKind]);

  const handleRowPause = useCallback((row: WaitRowViewModel) => {
    if (row.pauseAction) void setWaitEnabled({ kind: row.kind, id: row.id }, row.pauseAction === 'resume');
  }, [setWaitEnabled]);

  const hasLoadedOnce = listData !== null;
  const initialLoading = !firstAttemptSettled && !hasLoadedOnce;
  const hasMore = Boolean(listData && listData.scopeKey === scopeKey && listData.hasMore);

  const detailNode = selection ? (
    <WaitOpenView
      key={selectionKey ?? undefined}
      model={openedModel}
      loading={detailLoading}
      runsLoading={runsLoading}
      runsError={runsError}
      error={detailError}
      onRetry={() => void fetchOpened(selection)}
      onBack={handleBack}
      backMobileOnly
      autoFocusTitle={typeof window !== 'undefined' && window.innerWidth < 1024}
      canEdit={canEdit}
      mutating={selectionKey !== null && mutatingKeys.has(selectionKey)}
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
        backTo={ownerBot ? contactCardPath(ownerBot.handle) : '/contacts'}
        backLabel={ownerBot ? displayName(ownerBot) : null}
        ownerFilterLabel={ownerFilterLabel}
        onClearOwnerFilter={ownerParam ? handleClearOwnerFilter : undefined}
        initialLoading={initialLoading}
        hasLoadedOnce={hasLoadedOnce}
        error={listError}
        onRetry={() => void fetchListRef.current({ background: false, forceApply: true })}
        hasMore={hasMore}
        loadingMore={loadingMore}
        onLoadMore={() => triggerLoadMore('manual')}
        loadMoreSentinelRef={loadMoreSentinelRef}
        selectedKey={selectionKey}
        onSelect={handleSelect}
        onRowPause={canEdit ? handleRowPause : undefined}
        onRowDelete={canEdit ? setRowToDelete : undefined}
        pendingKeys={mutatingKeys}
        detail={detailNode}
        onOpenCreate={canCreate ? () => setCreateOpen(true) : undefined}
        runsTo="/harness?tab=runs"
        bannerEnabled={bannerEnabled}
        bannerPending={bannerPending}
        canManageBanner={canManageBanner}
        onToggleBanner={onToggleBanner}
        onListPointerEnter={onListPointerEnter}
        onListPointerMove={onListPointerMove}
        onListPointerLeave={onListPointerLeave}
        onListPointerDown={onListPointerDown}
        onListPointerUp={onListPointerUp}
      />
      {rowToDelete ? (
        <ConfirmDialog
          open
          onOpenChange={(open) => { if (!open) setRowToDelete(null); }}
          title={t('harness.row.delete')}
          description={t(rowToDelete.kind === 'task' ? 'harness.row.deleteConfirmTask' : 'harness.row.deleteConfirmWatch', { name: rowToDelete.title })}
          confirmLabel={t('harness.row.delete')}
          destructive
          onConfirm={async () => {
            await deleteWait({ kind: rowToDelete.kind, id: rowToDelete.id });
            setRowToDelete(null);
          }}
        />
      ) : null}
      {createOpen ? (
        <CreateViaChatDialog kind="task" chooseKind onClose={() => setCreateOpen(false)} />
      ) : null}
    </div>
  );
}
