import type { TFunction } from 'i18next';
import type { TranslationKey } from '@/i18n/types';
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft,
  Activity,
  Calendar,
  ChevronRight,
  Eye,
  History,
  RefreshCw,
  AlertTriangle,
  CheckCircle2,
  XCircle,
  Loader2,
  Clock,
  PauseCircle,
  Bot,
  MessageSquare,
  MessageSquareOff,
  ArrowUpRight,
} from 'lucide-react';
import clsx from 'clsx';
import { Link, useSearchParams } from 'react-router-dom';

import { useApi } from '../../context/ApiContext';
import { isAuthorizationRefusal } from '../../lib/apiClient/authRefusal';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { displayEffortForMenu } from '../../lib/effortOptions';
import { useKnownEffortMenus } from '../../lib/modelLabelMemory';
import { harnessRunsEmptyStateKey, TAB_ORDER, type TabKey } from './harnessTabs';
import type {
  HarnessDefinitionCounts,
  HarnessRun,
  HarnessRunCounts,
  HarnessRunStatus,
  HarnessSessionSummary,
  HarnessTask,
  HarnessWatch,
  VibeAgentBrief,
} from '../../context/ApiContext';
import { formatRelativeTime } from '../../lib/relativeTime';
import { formatLocalDateTime } from '../../lib/datetime';
import { formatElapsed, runElapsedSeconds } from '../../lib/agentGraph';
import { useLatestRef } from '../../lib/useLatestRef';
import { useVisibleNow } from '../../lib/useVisibleNow';
import { PlatformIcon } from '../visual/PlatformIcon';
import { CapabilityTabs } from './CapabilityTabs';
import { useIncrementalList } from './useIncrementalList';
import { SearchBox } from '../ui/search-box';
import {
  BLANK_SESSION_SUMMARY,
  DEFAULT_HIDDEN_RUN_TYPES,
  harnessSessionState,
  runRowTitle,
  runStatusLabel,
  runTypeLabel,
  runTypeOptions,
} from './harnessRuns';
import {
  definitionActiveCount,
  definitionEndedByWaiter,
  definitionExitCodeTone,
  definitionHealth,
  definitionFailureSummaryKey,
  definitionProcessingHealth,
  definitionRowTitle,
  formatCommandLine,
  formatWallTime,
  humanizeCron,
  humanizeTime,
  isWallClockTimestamp,
  lifecycleLabel,
  runCommandSnapshotLine,
  taskCommandPreview,
  taskIsCommand,
  taskOnFailure,
  taskOnFailureLabelKey,
  taskTimeout,
  waiterExpectedAlive,
} from './harnessLifecycle';
import type { HarnessDefinitionKind } from './harnessLifecycle';
import {
  agentDisplayName,
  harnessBackendLabel,
  isHarnessAgentRemoved,
  loadHarnessAgentCatalog,
  type HarnessAgentRecord,
} from './harnessAgents';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Switch } from '../ui/switch';
import { isConfiguredAssistantId } from '@/lib/agentBackends';

// Detail-panel schedule, in words. The literal it was derived from is printed
// beside it by the caller — humanizing must never be the only copy of a value
// an operator may need to paste back into a CLI.
function formatSchedule(task: HarnessTask, t: TFunction): string {
  if (task.cron) return humanizeCron(task.cron, t);
  // A one-shot's ``run_at`` is stored as the user typed it, which is usually a
  // wall-clock reading in ``task.timezone`` with no offset. The scheduler has
  // already resolved it against that zone — take its answer. Only when it
  // promises nothing (already fired, or paused) fall back to the literal, and
  // then say which zone the clock belongs to instead of implying the viewer's.
  if (task.run_at) {
    if (task.next_run_at) return humanizeTime(task.next_run_at, t);
    if (isWallClockTimestamp(task.run_at)) return formatWallTime(task.run_at, task.timezone, t);
    return humanizeTime(task.run_at, t);
  }
  return task.schedule_type || t('harness.unknownSchedule');
}

// The limit a command definition's next fire runs under, in one phrase. Three
// distinct states, and none of them may be rendered as another: a stored positive
// value is the user's own number, a stored 0 is no limit at all, and no stored value
// means the executor's default applies — which is a real limit, so it is named and
// marked as the default rather than left out.
function formatTimeout(
  task: HarnessTask,
  t: TFunction,
): string {
  const { seconds, isDefault } = taskTimeout(task);
  if (seconds <= 0) return t('harness.detail.timeoutNone');
  if (isDefault) {
    return t('harness.detail.timeoutDefault', { duration: formatElapsed(seconds, t) });
  }
  return t('harness.detail.timeoutSeconds', { seconds });
}

// Run outcome status segments.
const RUN_STATUS_FILTERS = ['all', 'queued', 'running', 'succeeded', 'failed', 'canceled'] as const;
const RUN_STATUS_OPTIONS = RUN_STATUS_FILTERS.map((value) => ({
  value,
  labelKey: `harness.runStatus.${value}` as const,
}));

// ``default`` hides heartbeats, ``all`` shows every type, anything else is an
// exact run_type match. Kept as one value so the selector has a single source
// of truth for what is on screen.
// 'default', 'all', or a run_type. Deliberately not a union over RUN_TYPES: the
// selector also offers types read back from the ledger that the UI has no
// built-in name for, and those are just as selectable.
type RunTypeFilter = string;

const PAGE_LIMIT = 30;
const SSE_REFRESH_DEBOUNCE_MS = 250;
const SSE_REFRESH_MAX_WAIT_MS = 1_000;
const EMPTY_DEFINITION_COUNTS: HarnessDefinitionCounts = {
  total: 0,
  running: 0,
  waiting: 0,
  paused: 0,
  finished: 0,
};
const EMPTY_RUN_COUNTS: HarnessRunCounts = {
  all: 0,
  queued: 0,
  running: 0,
  succeeded: 0,
  failed: 0,
  canceled: 0,
};

export const HarnessPage: React.FC = () => {
  const { t } = useTranslation();
  const api = useApi();
  // Harness is an editor surface, but this banner is one shared instance
  // preference: `PUT /api/workbench/prefs` is member-tier, so below that the
  // switch must read as read-only instead of silently reverting.
  const { capabilities } = useInstanceAuthorization();
  const canManageBanner = capabilities.can_manage_instance;
  const [runs, setRuns] = useState<HarnessRun[]>([]);
  const [taskCounts, setTaskCounts] = useState<HarnessDefinitionCounts>(EMPTY_DEFINITION_COUNTS);
  const [watchCounts, setWatchCounts] = useState<HarnessDefinitionCounts>(EMPTY_DEFINITION_COUNTS);
  const [runCounts, setRunCounts] = useState<HarnessRunCounts>(EMPTY_RUN_COUNTS);
  // Filter-scoped run counts (the tab badge stays global). Same filters feed
  // this and the list, so the "shown / total" hint can never contradict the rows.
  const [queryRunCounts, setQueryRunCounts] = useState<HarnessRunCounts>(EMPTY_RUN_COUNTS);
  const [runsHasMore, setRunsHasMore] = useState(false);
  // Run types the ledger actually holds, so the selector can offer one that
  // predates or postdates RUN_TYPES instead of stranding those rows under All.
  const [presentRunTypes, setPresentRunTypes] = useState<string[]>([]);
  const [runsPage, setRunsPage] = useState(1);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<HarnessRun | null>(null);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [detailFailed, setDetailFailed] = useState(false);
  const [agentsByName, setAgentsByName] = useState<Record<string, VibeAgentBrief>>({});
  const [search, setSearch] = useState('');
  // Default "all": a run history with the failures filtered out by default
  // would hide exactly what the user came to look at.
  const [runStatusFilter, setRunStatusFilter] = useState<HarnessRunStatus | 'all'>('all');
  const [runTypeFilter, setRunTypeFilter] = useState<RunTypeFilter>('default');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const refreshSeq = useRef(0);
  const agentRefreshSeq = useRef(0);
  const [searchParams, setSearchParams] = useSearchParams();
  // Global background-work banner toggle (spec req 2), persisted server-side.
  const [bannerEnabled, setBannerEnabled] = useState(true);
  const [bannerPending, setBannerPending] = useState(false);

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSearch(search.trim()), 250);
    return () => window.clearTimeout(timeout);
  }, [search]);

  const runParam = searchParams.get('run');
  useEffect(() => {
    setSelectedRunId(runParam || null);
  }, [runParam]);

  // Global banner toggle: read once, default ON on any error.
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

  const onToggleBanner = useCallback(
    async (next: boolean) => {
      // Derived from the live capability, so a mid-session revocation refuses the
      // write in the same render the switch goes disabled.
      if (!canManageBanner) return;
      setBannerEnabled(next); // optimistic
      setBannerPending(true);
      try {
        const prefs = await api.setBackgroundWorkBannerEnabled(next);
        setBannerEnabled(prefs?.background_work_banner_enabled !== false);
      } catch {
        setBannerEnabled(!next); // revert on failure
      } finally {
        setBannerPending(false);
      }
    },
    [api, canManageBanner],
  );

  const sseRefreshTimerRef = useRef<number | null>(null);
  const sseRefreshMaxTimerRef = useRef<number | null>(null);

  const clearScheduledSseRefresh = useCallback(() => {
    if (sseRefreshTimerRef.current !== null) {
      window.clearTimeout(sseRefreshTimerRef.current);
      sseRefreshTimerRef.current = null;
    }
    if (sseRefreshMaxTimerRef.current !== null) {
      window.clearTimeout(sseRefreshMaxTimerRef.current);
      sseRefreshMaxTimerRef.current = null;
    }
  }, []);

  const refresh = useCallback(async (options?: { silent?: boolean }) => {
    const silent = options?.silent === true;
    clearScheduledSseRefresh();
    const seq = refreshSeq.current + 1;
    refreshSeq.current = seq;
    const isCurrent = () => refreshSeq.current === seq;
    if (!silent) {
      setLoading(true);
      setLoadFailed(false);
    }
    const query = debouncedSearch || undefined;
    try {
      const result = await api.getHarnessBootstrap({
        tab: 'runs',
        status: runStatusFilter === 'all' ? undefined : runStatusFilter,
        run_type: runTypeFilter !== 'default' && runTypeFilter !== 'all' ? runTypeFilter : undefined,
        exclude_run_type: runTypeFilter === 'default' ? DEFAULT_HIDDEN_RUN_TYPES : undefined,
        query,
        page: runsPage,
        limit: PAGE_LIMIT,
        quiet: true,
      });
      if (!isCurrent()) return;
      const page = result?.page as Awaited<ReturnType<typeof api.listHarnessRuns>> | undefined;
      if (!result?.counts || !page || !Array.isArray(page.runs)) {
        throw new Error('Invalid harness bootstrap response');
      }
      setLoadFailed(false);
      setTaskCounts(result.counts.tasks);
      setWatchCounts(result.counts.watches);
      setRunCounts(result.counts.runs);
      setRuns(page.runs);
      setQueryRunCounts(page.counts);
      setRunsHasMore(page.has_more);
      if (page.run_types) setPresentRunTypes(page.run_types);
      setLoaded(true);
    } catch (err) {
      if (!isCurrent()) return;
      if (isAuthorizationRefusal(err)) {
        setRuns([]);
        setTaskCounts(EMPTY_DEFINITION_COUNTS);
        setWatchCounts(EMPTY_DEFINITION_COUNTS);
        setRunCounts(EMPTY_RUN_COUNTS);
        setQueryRunCounts(EMPTY_RUN_COUNTS);
        setRunsHasMore(false);
        setSelectedRunId(null);
        setSelectedRun(null);
        setLoaded(false);
      }
      setLoadFailed(true);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [
    api,
    clearScheduledSseRefresh,
    debouncedSearch,
    runStatusFilter,
    runTypeFilter,
    runsPage,
  ]);
  const refreshRef = useLatestRef(refresh);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const refreshAgents = useCallback(async () => {
    const seq = agentRefreshSeq.current + 1;
    agentRefreshSeq.current = seq;
    try {
      const agents = await loadHarnessAgentCatalog(api);
      if (agentRefreshSeq.current === seq) setAgentsByName(agents);
    } catch {
      // Harness data remains usable when the optional Agent metadata lookup fails.
    }
  }, [api]);
  const refreshAgentsRef = useLatestRef(refreshAgents);

  useEffect(() => {
    void refreshAgents();
    return () => {
      agentRefreshSeq.current += 1;
    };
  }, [refreshAgents]);

  const scheduleSseRefresh = useCallback(() => {
    if (sseRefreshTimerRef.current !== null) {
      window.clearTimeout(sseRefreshTimerRef.current);
    }
    const flush = () => {
      clearScheduledSseRefresh();
      void refreshRef.current({ silent: true });
      void refreshAgentsRef.current();
    };
    sseRefreshTimerRef.current = window.setTimeout(flush, SSE_REFRESH_DEBOUNCE_MS);
    if (sseRefreshMaxTimerRef.current === null) {
      sseRefreshMaxTimerRef.current = window.setTimeout(flush, SSE_REFRESH_MAX_WAIT_MS);
    }
  }, [clearScheduledSseRefresh, refreshAgentsRef, refreshRef]);

  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      // Refresh the Agent catalog on reconnect or Bot changes.
      onConnected: () => {
        void refreshAgentsRef.current();
      },
      onBotsChanged: () => {
        void refreshAgentsRef.current();
      },
      onAuthorizationChanged: () => {
        setRuns([]);
        setTaskCounts(EMPTY_DEFINITION_COUNTS);
        setWatchCounts(EMPTY_DEFINITION_COUNTS);
        setRunCounts(EMPTY_RUN_COUNTS);
        setQueryRunCounts(EMPTY_RUN_COUNTS);
        setRunsHasMore(false);
        setSelectedRunId(null);
        setSelectedRun(null);
        setLoaded(false);
        void refreshRef.current();
      },
      // A definition or run row changed somewhere else -- coalesce bursts into
      // one silent bootstrap refetch and one Agent catalog refresh without
      // flickering the loading indicator or polling per frame.
      onDefinitionsUpdated: scheduleSseRefresh,
      onRunsUpdated: scheduleSseRefresh,
    });
    return () => {
      disconnect();
      clearScheduledSseRefresh();
    };
  }, [api, clearScheduledSseRefresh, refreshAgentsRef, scheduleSseRefresh]);

  // Fetch run detail (stdout/stderr) whenever a run is selected so the
  // detail panel always shows the full body, not just the list excerpt.
  useEffect(() => {
    if (!selectedRunId) {
      setSelectedRun(null);
      setDetailFailed(false);
      return;
    }
    let cancelled = false;
    setDetailFailed(false);
    api
      .getHarnessRun(selectedRunId, { quiet: true })
      .then((result) => {
        if (!cancelled && result.ok) {
          setSelectedRun(result.run);
          setDetailFailed(false);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        if (isAuthorizationRefusal(err)) {
          setSelectedRun(null);
        }
        setDetailFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [api, selectedRunId]);

  const counts = useMemo(
    () => ({
      tasks: definitionActiveCount(taskCounts),
      watches: definitionActiveCount(watchCounts),
      runs: runCounts.all,
    }),
    [taskCounts, watchCounts, runCounts.all],
  );

  const hasSelection = !!selectedRun;
  const availableRunTypes = useMemo(() => runTypeOptions(presentRunTypes), [presentRunTypes]);
  const totalForTab = queryRunCounts.all;
  const statusCount = useCallback(
    (option: string) => (queryRunCounts as Record<string, number>)[option] ?? 0,
    [queryRunCounts],
  );
  const shownForTab = statusCount(runStatusFilter);
  // The shown/total hint only says something when a status narrows the set.
  // The run-type default is stated by the selector itself ("Default (no
  // heartbeats)"), so it needs no second, always-equal "3200/3200" readout.
  const filtersActive = !!search || runStatusFilter !== 'all';

  const resetPaging = useCallback(() => {
    setRunsPage(1);
    setSelectedRunId(null);
  }, []);

  const onStatusFilterChange = useCallback(
    (option: string) => {
      setRunStatusFilter(option as HarnessRunStatus | 'all');
      resetPaging();
    },
    [resetPaging],
  );

  const onRetry = useCallback(() => {
    void refreshRef.current();
  }, [refreshRef]);

  const onSelectRun = useCallback((id: string) => setSelectedRunId(id), []);
  const onRunsPageChange = useCallback((page: number) => {
    setRunsPage(page);
    setSelectedRunId(null);
  }, []);
  const onClearSelection = useCallback(() => setSelectedRunId(null), []);
  const runsResetKey = `${runsPage}\0${debouncedSearch}\0${runStatusFilter}\0${runTypeFilter}`;
  const onSearchChange = useCallback((next: string) => {
    setSearch(next);
    resetPaging();
  }, [resetPaging]);
  const onRunTypeFilterChange = useCallback((e: React.ChangeEvent<HTMLSelectElement>) => {
    setRunTypeFilter(e.target.value as RunTypeFilter);
    resetPaging();
  }, [resetPaging]);

  return (
    <div className="mx-auto flex w-full max-w-[1180px] flex-col gap-5 py-2">
      <CapabilityTabs />
      {/* Header */}
      <div className="flex items-center gap-4">
        <div className="flex size-12 shrink-0 items-center justify-center rounded-2xl border border-violet/30 bg-violet/[0.08] text-violet-ink shadow-decor-md-violet">
          <Activity className="size-5" />
        </div>
        <div className="flex flex-1 flex-col">
          <h1 className="text-2xl font-bold text-foreground">{t('waits.runsRow')}</h1>
          <p className="text-[13px] text-muted">{t('harness.subtitle')}</p>
        </div>
        <Button type="button" variant="outline" size="xs" onClick={() => refresh()} disabled={loading}>
          <RefreshCw className={clsx('size-3.5', loading && 'animate-spin')} />
          {t('common.refresh')}
        </Button>
      </div>

      {/* Global background-work banner toggle (spec req 2). Off → the workbench
          chat banner never renders in any session; data/API unaffected. */}
      <div className="flex items-center justify-between gap-4 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0">
        <div className="min-w-0">
          <div className="text-sm font-semibold text-foreground">{t('harness.bannerToggle.title')}</div>
          <div className="text-[12px] text-muted">
            {canManageBanner ? t('harness.bannerToggle.description') : t('harness.bannerToggle.readOnlyHint')}
          </div>
        </div>
        <Switch
          checked={bannerEnabled}
          onCheckedChange={onToggleBanner}
          disabled={bannerPending || !canManageBanner}
          label={t('harness.bannerToggle.title')}
        />
      </div>

      {/* Tab row: Tasks and Watches are doors back to `/harness` (`WaitsPage`). */}
      <div className="flex items-center gap-0 overflow-x-auto border-b border-border">
        {TAB_ORDER.map((key) => {
          const active = key === 'runs';
          const count = counts[key];
          return (
            <button
              key={key}
              type="button"
              onClick={() => {
                setSelectedRunId(null);
                if (key !== 'runs') {
                  setSearchParams(
                    (prev) => {
                      const next = new URLSearchParams(prev);
                      next.delete('tab');
                      next.delete('run');
                      return next;
                    },
                    { replace: false },
                  );
                }
              }}
              className={clsx(
                'flex shrink-0 items-center gap-2 whitespace-nowrap px-4 py-3 text-[13px] transition',
                active ? 'border-b-2 border-violet font-bold text-violet-ink' : 'font-medium text-muted hover:text-foreground',
              )}
            >
              <HarnessTabIcon tab={key} active={active} />
              {t(`harness.tabs.${key}`)}
              {loaded && (
                <span
                  className={clsx(
                    'rounded-full border px-1.5 py-0 font-mono text-[9px] font-bold',
                    active
                      ? 'border-violet/30 bg-violet/[0.10] text-violet-ink'
                      : 'border-edge text-muted bg-field',
                  )}
                >
                  {count}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {/* Search + outcome status filter + run type selector */}
      <div className="flex flex-wrap items-center gap-2.5">
        <SearchBox
          value={search}
          onValueChange={onSearchChange}
          placeholder={t('harness.searchRunsPlaceholder')}
          className="w-full sm:w-[320px]"
        />
        <div className="flex rounded-md border border-edge bg-surface p-0.5 shadow-elevation-0">
          {RUN_STATUS_OPTIONS.map(({ value: opt, labelKey }) => (
            <button
              key={opt}
              type="button"
              onClick={() => onStatusFilterChange(opt)}
              className={clsx(
                'rounded px-2.5 py-1 text-[11px] font-medium transition',
                runStatusFilter === opt
                  ? 'bg-violet/[0.12] text-violet-ink'
                  : 'text-muted hover:text-foreground',
              )}
            >
              {t(labelKey)}
              {loaded && (
                <span
                  className={clsx(
                    'ml-1 tabular-nums',
                    runStatusFilter === opt ? 'text-violet-ink/70' : 'text-muted/70',
                  )}
                >
                  {statusCount(opt)}
                </span>
              )}
            </button>
          ))}
        </div>
        {/* Heartbeat rows are hidden by default (plan D1). The selector is
            where that default is stated and undone — it must never read as
            an unfiltered list that happens to be short. */}
        <select
          value={runTypeFilter}
          onChange={onRunTypeFilterChange}
          aria-label={t('harness.runTypeFilter.label')}
          className="h-9 rounded-md border border-field-edge bg-field px-2.5 text-[11px] font-medium text-foreground outline-none transition-colors focus:border-ring focus-visible:ring-2 focus-visible:ring-ring"
        >
          <option value="default">{t('harness.runTypeFilter.default')}</option>
          <option value="all">{t('harness.runTypeFilter.all')}</option>
          {availableRunTypes.map((type) => (
            <option key={type} value={type}>
              {runTypeLabel(type, t)}
            </option>
          ))}
        </select>
        {filtersActive && loaded && (
          <span className="ml-auto font-mono text-[10px] text-muted">
            {t('harness.filtered', { shown: shownForTab, total: totalForTab })}
          </span>
        )}
      </div>

      {loaded && loadFailed && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
        >
          <span>{t('waits.loadError')}</span>
          <Button type="button" variant="outline" size="xs" onClick={() => void refresh()} disabled={loading}>
            {t('common.retry')}
          </Button>
        </div>
      )}

      {detailFailed && !loadFailed && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
          {t('waits.open.loadError')}
        </div>
      )}

      {/* Body — list takes the leftover space; detail card only renders
          when a run is selected. ``minmax(0,1fr)`` keeps the list
          column from refusing to shrink, which was letting long rows
          push the right-side card past the viewport edge. */}
      <div
        className={clsx(
          'grid gap-5',
          hasSelection ? 'grid-cols-1 lg:grid-cols-[minmax(0,1fr)_440px]' : 'grid-cols-1',
        )}
      >
        <div className={clsx('flex min-w-0 flex-col gap-2', hasSelection && 'max-lg:hidden')}>
          <RunsList
            runs={runs}
            agentsByName={agentsByName}
            loading={loading}
            loaded={loaded}
            loadFailed={loadFailed}
            onRetry={onRetry}
            hasStoredRows={runCounts.all > 0}
            selectedId={selectedRunId}
            onSelect={onSelectRun}
            page={runsPage}
            hasMore={runsHasMore}
            onPageChange={onRunsPageChange}
            sliceResetKey={runsResetKey}
          />
        </div>

        {hasSelection && selectedRun && (
          <div className="flex min-w-0 flex-col gap-3 self-start rounded-xl border border-edge bg-surface p-5 shadow-elevation-0">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onClearSelection}
              className="-mt-1 h-auto gap-1.5 self-start px-0 text-[12px] font-medium text-muted hover:bg-transparent hover:text-foreground lg:hidden"
            >
              <ArrowLeft className="size-3.5" />
              {t('common.back')}
            </Button>
            <RunDetail run={selectedRun} agent={agentsByName[selectedRun.agent_name ?? '']} />
          </div>
        )}
      </div>
    </div>
  );
};

interface TabIconProps {
  tab: TabKey;
  active: boolean;
}

const HarnessTabIcon: React.FC<TabIconProps> = memo(function HarnessTabIcon({ tab, active }) {
  const cls = clsx('size-3.5', active ? 'text-violet-ink' : 'text-muted');
  if (tab === 'tasks') return <Calendar className={cls} />;
  if (tab === 'watches') return <Eye className={cls} />;
  return <History className={cls} />;
});

interface HarnessPagerProps {
  page: number;
  hasMore: boolean;
  onPageChange: (page: number) => void;
}

const HarnessPager: React.FC<HarnessPagerProps> = memo(function HarnessPager({ page, hasMore, onPageChange }) {
  const { t } = useTranslation();
  if (page <= 1 && !hasMore) return null;
  return (
    <div className="mt-2 flex items-center justify-end gap-2 px-1">
      <Button
        type="button"
        variant="outline"
        size="xs"
        disabled={page <= 1}
        onClick={() => onPageChange(page - 1)}
        className="h-7 px-2 font-mono text-[10px]"
      >
        {t('common.previous')}
      </Button>
      <span className="font-mono text-[10px] text-muted">{t('harness.pageLabel', { page })}</span>
      <Button
        type="button"
        variant="outline"
        size="xs"
        disabled={!hasMore}
        onClick={() => onPageChange(page + 1)}
        className="h-7 px-2 font-mono text-[10px]"
      >
        {t('common.next')}
      </Button>
    </div>
  );
});

// ---------------------------------------------------------------------------
// Exported badges & detail panes (used by tests & other surfaces)
// ---------------------------------------------------------------------------

// Derived health, on the LIST row rather than only in the detail pane. A cron
// task failing every night used to render identically to one succeeding every
// night: the only failure signal was ``last_error``, which lives behind a click,
// and the row's alert channel was driven by ``lifecycle_detail`` — null unless the
// row is ``finished``, which a recurring definition never is.
//
// ``healthy`` renders nothing — a badge on every passing row is noise, and the
// silence is what makes the other three worth looking at.
//
// ``unknown`` does render. The server emits it when the health read failed or
// the stored metadata was malformed, so it is a rare fault state, not a noisy
// one; rendering it as nothing produced a spotless Harness list at precisely the
// moment the failure signal could not be computed, which is the opposite of what
// the projection contract promises. Muted rather than pink or amber, because
// what is broken is the reporting path, not necessarily the definition.
export const HealthBadge: React.FC<{ row: HarnessTask | HarnessWatch }> = memo(function HealthBadge({ row }) {
  const { t } = useTranslation();
  const health = definitionHealth(row);
  if (health !== 'failing' && health !== 'degraded' && health !== 'unknown') return null;
  const failureSummaryKey = definitionFailureSummaryKey(row);
  // No count on ``unknown``: both counters come from the same run history this
  // row could not read, so printing one would put a number on nothing.
  const count = health === 'unknown' ? 0 : health === 'failing' ? row.consecutive_failures : row.recent_failures;
  return (
    <Badge
      variant="secondary"
      className={clsx(
        'shrink-0 font-mono text-[9px] uppercase',
        health === 'failing' ? 'text-pink-ink' : health === 'degraded' ? 'text-amber' : 'text-muted',
      )}
      title={failureSummaryKey ? t(failureSummaryKey) : undefined}
    >
      {t(`harness.health.${health}`)}
      {count > 1 ? ` ${count}` : ''}
    </Badge>
  );
});

const visibleProcessingHealth = (row: HarnessWatch) => {
  const health = definitionProcessingHealth(row);
  return health === 'failing' || health === 'degraded' || health === 'unknown' ? health : null;
};

export const ProcessingHealthBadge: React.FC<{ row: HarnessWatch }> = memo(function ProcessingHealthBadge({ row }) {
  const { t } = useTranslation();
  const health = visibleProcessingHealth(row);
  if (!health) return null;
  const count =
    health === 'unknown'
      ? 0
      : health === 'failing'
        ? row.processing_consecutive_failures || 0
        : row.processing_recent_failures || 0;
  return (
    <Badge
      variant="secondary"
      className={clsx(
        'shrink-0 font-mono text-[9px] uppercase',
        health === 'failing' ? 'text-pink-ink' : health === 'degraded' ? 'text-amber' : 'text-muted',
      )}
    >
      {t(`harness.processingHealth.${health}`)}
      {count > 1 ? ` ${count}` : ''}
    </Badge>
  );
});

// What a task *does*, when that is not the default. A command task runs a
// subprocess instead of prompting an Agent, and nothing else on the row says so:
// the schedule chip, the state dot and the second line read identically for both
// kinds, so an operator scanning the list had no way to tell a shell task from a
// message task without opening it.
//
// A message task gets no chip — the same philosophy as ``HealthBadge``'s
// ``healthy``: the overwhelming majority are message tasks, a chip on every one
// of them is noise, and the silence is what makes this chip worth reading.
// Watches are excluded outright: every watch runs a command, so the chip would
// say nothing there (their ``kind`` chip already reads once/continuous).
export const TaskKindBadge: React.FC<{ row: HarnessTask | HarnessWatch; kind: HarnessDefinitionKind }> = memo(
  function TaskKindBadge({ row, kind }) {
    const { t } = useTranslation();
    if (kind !== 'task' || !taskIsCommand(row)) return null;
    return (
      <Badge variant="secondary" className="shrink-0 font-mono text-[9px] uppercase" title={taskCommandPreview(row)}>
        {t('harness.taskKind.command')}
      </Badge>
    );
  },
);

/** What to print for a command task that stores no working directory of its own.
 *
 * Names the CHAIN the fire actually walks (``_execute_command_task``) -- the bound
 * Session's workdir read live, then ``runtime.default_cwd``, then the Avibe state
 * directory -- rather than an outcome the pane cannot verify. "Session working
 * directory" was the wrong promise: ``_bound_session_workdir`` answers ``None`` for a
 * deleted row, a NULL workdir or a failed read, and every fallback is
 * ``isdir``-validated besides, so the command can land further down the chain while the
 * pane names a Session. The last term is not decoration either -- ``default_cwd`` is
 * unset on a fresh install and revalidated on every fire, so "Runtime default" alone
 * named a specific config key that the run may never reach.
 *
 * Where the pane can already see the first term is impossible -- no binding at all, or
 * one whose Session row is gone (the same ``deleted`` state the Session field prints
 * two rows up) -- it drops that term instead of contradicting itself.
 */
function commandCwdFallbackKey(task: HarnessTask): TranslationKey {
  const state = harnessSessionState(task, task.session_id);
  return state === 'none' || state === 'deleted'
    ? 'harness.detail.cwdRuntimeDefault'
    : 'harness.detail.cwdFromSession';
}

interface TaskDetailProps {
  task: HarnessTask;
  agent?: VibeAgentBrief;
  onToggleEnabled: () => void;
  pending: boolean;
}

/** Agent, Session, session mode, delivery and the message they carry.
 *
 * One component because they are one answer -- who runs this, where it lands -- and
 * because a command task needs that answer said differently: it routes only a FAILURE,
 * and its message is triage guidance rather than the payload of every run. Both
 * differences are wording and framing, so they are props here instead of a second copy
 * of the fields.
 */
const RoutingFields: React.FC<{
  task: HarnessTask;
  agent?: VibeAgentBrief;
  group?: string;
  messageLabel: string;
  showMessage: boolean;
}> = ({ task, agent, group, messageLabel, showMessage }) => {
  const { t } = useTranslation();
  const fields = (
    <>
      <DetailField label={t('harness.detail.agent')}>
        <DetailAgent agentName={task.agent_name} agent={agent} record={task} />
      </DetailField>
      <DetailField label={t('harness.detail.session')}>
        <DetailSession summary={task} sessionId={task.session_id} />
      </DetailField>
      <div className="grid grid-cols-2 gap-4">
        <DetailField label={t('harness.detail.sessionPolicy')}>
          <span className="text-[12px] text-foreground">{sessionPolicyLabel(task.session_policy, t)}</span>
        </DetailField>
        <DetailField label={t('harness.detail.delivery')}>
          <span className="text-[12px] text-foreground">{deliveryLabel(task.post_to, t)}</span>
        </DetailField>
      </div>
      {showMessage && (
        <DetailField label={messageLabel}>
          <pre className="max-h-44 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {task.message || task.prompt || '—'}
          </pre>
        </DetailField>
      )}
    </>
  );
  return group ? <DetailGroup label={group}>{fields}</DetailGroup> : fields;
};

export const TaskDetail: React.FC<TaskDetailProps> = memo(function TaskDetail({ task, agent, onToggleEnabled, pending }) {
  const { t } = useTranslation();
  const isCommand = taskIsCommand(task);
  const commandPreview = isCommand ? taskCommandPreview(task) : '';
  const failurePolicy = taskOnFailure(task);
  const escalates = isCommand && (failurePolicy === 'agent' || (failurePolicy === 'auto' &&
    Boolean(task.session_id || task.session_key || task.session_policy === 'create_per_run')));
  const routesSomewhere =
    !isCommand ||
    escalates ||
    Boolean(task.agent_name) ||
    Boolean(task.session_id) ||
    Boolean(task.session_key) ||
    Boolean(task.post_to) ||
    Boolean(task.deliver_key);
  const title = definitionRowTitle(task, isCommand ? commandPreview : t('harness.kind.task'));
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex min-w-0 items-center gap-2">
        <Calendar className="size-4 shrink-0 text-violet-ink" />
        <div className="min-w-0 flex-1 truncate text-[15px] font-bold text-foreground" title={title}>
          {title}
        </div>
        <LifecyclePill row={task} />
        <Switch
          checked={task.enabled}
          onCheckedChange={onToggleEnabled}
          label={t(task.enabled ? 'harness.row.disable' : 'harness.row.enable')}
          disabled={pending}
        />
      </div>
      {/* Same anatomy and position as ``WatchDetail``'s command field — the two
          run a subprocess the same way, so they read the same way. The preview
          truncates for the header; this is the copyable full text. */}
      {isCommand && (
        <DetailField label={t('harness.detail.command')}>
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {formatCommandLine(task.shell_command, task.command) || '—'}
          </pre>
        </DetailField>
      )}
      {/* Where the command runs and how long it may take -- process mechanics, so they
          sit with the command rather than with the failure lane below. ``WatchDetail``
          has shown the working directory since it shipped; the task pane never did, so
          a scheduled command's directory was unanswerable from the UI even once
          ``--cwd`` stored one. A null is not "nowhere": the fire walks a chain, so the
          field names the chain rather than printing the em-dash a missing field would.
          */}
      {isCommand && (
        <div className="grid grid-cols-2 gap-4">
          <DetailField label={t('harness.detail.cwd')}>
            <code className="font-mono text-[11px] text-muted">
              {task.cwd || t(commandCwdFallbackKey(task))}
            </code>
          </DetailField>
          <DetailField label={t('harness.detail.timeout')}>
            {/* Always rendered, because a limit is always in force: a row with no
                stored timeout is run under the six-hour default, and hiding the
                field read as "no limit". A stored 0 IS "no limit" server-side, and
                printing "0s" would read as an instant kill — the opposite. The
                default is shown in duration words ("6h") because it is a policy
                constant nobody typed; a stored value is echoed in the seconds the
                user actually set. */}
            <span className="font-mono text-[11px] text-muted">{formatTimeout(task, t)}</span>
          </DetailField>
        </div>
      )}
      {/* The row humanizes the schedule; this is where the literal lives, so
          an operator can still read and copy the exact expression. */}
      <DetailField label={t('harness.detail.schedule')}>
        <span className="text-[12px] text-foreground">{formatSchedule(task, t)}</span>
        {(task.cron || task.run_at) && (
          <span className="ml-2 font-mono text-[10px] text-muted">{task.cron ?? task.run_at}</span>
        )}
        {task.timezone && <span className="ml-2 text-[10px] text-muted">{task.timezone}</span>}
      </DetailField>
      {task.next_run_at && (
        <DetailField label={t('harness.detail.nextRun')}>
          <span className="text-[12px] text-foreground">{humanizeTime(task.next_run_at, t)}</span>
          <span className="ml-2 font-mono text-[10px] text-muted">
            {formatLocalDateTime(task.next_run_at)}
          </span>
        </DetailField>
      )}
      {/* Routing, and only where there is something to route. These three label
          helpers all resolve a null to a CONCRETE answer — "Inherited default",
          "Existing", "Session" — which is right for a message task, whose null
          agent really is the inherited default. A command created with the CLI's
          default ``--on-failure none`` is bound to nothing at all, so the same
          rendering told the user it routes through an Agent it deliberately does
          not have. Shown as soon as anything here is real: an escalation turn
          (``--on-failure agent``), a pinned Agent, or a conversation a failure
          notice is delivered to. */}
      {/* BEFORE the routing it governs, not after it. "no Agent" is a deliberate
          configuration rather than an omission, so it is stated rather than left
          blank — and when it says the opposite, it is the sentence that makes the
          block below mean "only when this fails". */}
      {isCommand && (
        <DetailField label={t('harness.detail.onFailure')}>
          <span className="text-[12px] text-foreground">{t(`harness.onFailure.${taskOnFailureLabelKey(task)}`)}</span>
        </DetailField>
      )}
      {routesSomewhere && (
        <RoutingFields
          task={task}
          agent={agent}
          // Only an ESCALATING command task is describing a path it does not take on a
          // healthy day. A message task routes every run through these same fields, so
          // grouping them under a failure heading there would be a lie in the other
          // direction -- and so would grouping them for a command task whose
          // ``on_failure`` is ``none``. That row is exactly what SCT-043's gate keeps:
          // no Agent turn, but a real Session or delivery target carrying the failure
          // notice. Keyed on the same value the field above prints, so the pane cannot
          // say "Notice only (no Agent)" and "escalation" about one task.
          group={escalates ? t('harness.detail.escalation') : undefined}
          messageLabel={escalates ? t('harness.detail.triagePrompt') : t('harness.detail.message')}
          showMessage={Boolean(!isCommand || task.message || task.prompt)}
        />
      )}
      {/* A command task's ``prompt`` is empty by construction, so this field
          would render a bare em-dash under the heading "Message" — a promise of
          a message the task does not have. A command task that *also* carries
          one (``--on-failure agent``) shows it above, inside the escalation
          group, because that is the only thing it is. This is the leftover case:
          a stored message with nothing to route it, which no current CLI path
          creates and old rows still can. Shown rather than dropped. */}
      {!routesSomewhere && (task.message || task.prompt) && (
        <DetailField label={t('harness.detail.message')}>
          <pre className="max-h-44 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {task.message || task.prompt || '—'}
          </pre>
        </DetailField>
      )}
      {task.last_run_at && (
        <DetailField label={t('harness.detail.lastRun')}>
          <span className="font-mono text-[11px] text-muted">{formatLocalDateTime(task.last_run_at)}</span>
        </DetailField>
      )}
      {/* The verdict of the last command run, on the definition rather than only
          on the run row: a nightly command task's exit code is the one fact an
          operator wants without paging through the runs tab. Not gated on
          ``last_run_at`` — a stored exit code proves a run happened. */}
      <FailureDetails row={task} />
      {task.last_exit_code != null && (
        <DetailField label={t('harness.detail.lastExitCode')}>
          <span
            className={clsx(
              'font-mono text-[11px]',
              definitionExitCodeTone(task) === 'failure' ? 'text-pink-ink' : 'text-muted',
            )}
          >
            {task.last_exit_code}
          </span>
        </DetailField>
      )}
      {task.resume_blocked?.code === 'task_owner_session_unavailable' && (
        <DetailField label={t('harness.detail.pauseReason')}>
          <span className="text-[12px] text-muted">
            {t('harness.taskPauseReason.ownerSessionUnavailable')}
          </span>
        </DetailField>
      )}
      <DetailField label={t('harness.detail.id')}>
        <code className="font-mono text-[11px] text-muted">{task.id}</code>
      </DetailField>
    </div>
  );
});

interface WatchDetailProps {
  watch: HarnessWatch;
  agent?: VibeAgentBrief;
  onToggleEnabled: () => void;
  pending: boolean;
}

export const WatchDetail: React.FC<WatchDetailProps> = memo(function WatchDetail({ watch, agent, onToggleEnabled, pending }) {
  const { t } = useTranslation();
  const cmd = formatCommandLine(watch.shell_command, watch.command) || '—';
  const title = definitionRowTitle(watch, t('harness.kind.watch'));
  const endedByWaiter = definitionEndedByWaiter(watch);
  const showRuntime =
    watch.process_alive === true || (watch.process_alive === false && waiterExpectedAlive(watch));
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex min-w-0 items-center gap-2">
        <Eye className="size-4 shrink-0 text-violet-ink" />
        <div className="min-w-0 flex-1 truncate text-[15px] font-bold text-foreground" title={title}>
          {title}
        </div>
        <LifecyclePill row={watch} />
        <Switch
          checked={watch.enabled}
          onCheckedChange={onToggleEnabled}
          label={t(watch.enabled ? 'harness.row.disable' : 'harness.row.enable')}
          disabled={pending}
        />
      </div>
      <DetailField label={t('harness.detail.command')}>
        <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
          {cmd}
        </pre>
      </DetailField>
      <DetailField label={t('harness.detail.agent')}>
        <DetailAgent agentName={watch.agent_name} agent={agent} record={watch} />
      </DetailField>
      <DetailField label={t('harness.detail.session')}>
        <DetailSession summary={watch} sessionId={watch.session_id} />
      </DetailField>
      <div className="grid grid-cols-2 gap-4">
        <DetailField label={t('harness.detail.sessionPolicy')}>
          <span className="text-[12px] text-foreground">{sessionPolicyLabel(watch.session_policy, t)}</span>
        </DetailField>
        <DetailField label={t('harness.detail.delivery')}>
          <span className="text-[12px] text-foreground">{deliveryLabel(watch.post_to, t)}</span>
        </DetailField>
      </div>
      <DetailField label={t('harness.detail.cwd')}>
        <code className="font-mono text-[11px] text-muted">{watch.cwd || '—'}</code>
      </DetailField>
      <DetailField label={t('harness.detail.mode')}>
        <span className="font-mono text-[11px] text-muted">{watch.mode}</span>
      </DetailField>
      <DetailField label={t('harness.detail.followUp')}>
        <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
          {watch.message || watch.prefix || '—'}
        </pre>
      </DetailField>
      {watch.waiting_since && (
        <DetailField label={t('harness.detail.waitingSince')}>
          <span className="text-[12px] text-foreground">{humanizeTime(watch.waiting_since, t)}</span>
          <span className="ml-2 font-mono text-[10px] text-muted">
            {formatLocalDateTime(watch.waiting_since)}
          </span>
        </DetailField>
      )}
      {/* A live process remains useful diagnostics. A stopped process is news
          only while the shared predicate says this waiter should be running. */}
      {showRuntime && (
        <DetailField label={t('harness.detail.runtime')}>
          <span
            className={clsx('text-[12px]', watch.process_alive ? 'text-foreground' : 'text-pink-ink')}
          >
            {t(watch.process_alive ? 'harness.row.processAlive' : 'harness.row.processDead')}
          </span>
          {watch.runtime.pid != null && (
            <span className="ml-2 font-mono text-[10px] text-muted">
              pid {watch.runtime.pid}
              {watch.runtime.started_at && ` · ${formatLocalDateTime(watch.runtime.started_at)}`}
            </span>
          )}
        </DetailField>
      )}
      {endedByWaiter && (
        <DetailField label={t('harness.detail.finished')}>
          <span className="text-[12px] text-foreground">{t('harness.detail.endedByWaiter')}</span>
          {watch.retired_at && (
            <span className="ml-2 font-mono text-[10px] text-muted">
              {formatLocalDateTime(watch.retired_at)}
            </span>
          )}
        </DetailField>
      )}
      <FailureDetails row={watch} />
      {watch.last_exit_code != null && (
        <DetailField label={t('harness.detail.lastExitCode')}>
          <span
            className={clsx(
              'font-mono text-[11px]',
              definitionExitCodeTone(watch) === 'failure' ? 'text-pink-ink' : 'text-muted',
            )}
          >
            {watch.last_exit_code}
          </span>
        </DetailField>
      )}
      {visibleProcessingHealth(watch) && (
        <DetailField label={t('harness.detail.eventProcessing')}>
          <ProcessingHealthBadge row={watch} />
        </DetailField>
      )}
      <DetailField label={t('harness.detail.id')}>
        <code className="font-mono text-[11px] text-muted">{watch.id}</code>
      </DetailField>
    </div>
  );
});

// ---------------------------------------------------------------------------
// Runs tab
// ---------------------------------------------------------------------------

interface RunRowProps {
  run: HarnessRun;
  agent?: VibeAgentBrief;
  active: boolean;
  now: number;
  onSelect: (id: string) => void;
}

const RunRow: React.FC<RunRowProps> = memo(function RunRow({ run, agent, active, now, onSelect }) {
  const { t } = useTranslation();
  const handleSelect = useCallback(() => onSelect(run.id), [onSelect, run.id]);
  const typeLabel = runTypeLabel(run.run_type, t);
  const title = runRowTitle(run, typeLabel);
  const elapsed = runElapsedSeconds(run, now);
  // The whole row selects the run, but the trigger chip is its own link,
  // so the row can't be a <button> (no interactive descendants). An
  // absolutely-positioned overlay button takes the row click instead, and
  // the content opts out of pointer events except where it links.
  return (
    <div
      className={clsx(
        'relative rounded-lg border px-4 py-3 transition',
        active ? 'border-violet/40 bg-violet/[0.05]' : 'border-edge bg-surface hover:bg-foreground/[0.03] shadow-elevation-0',
      )}
    >
      <button
        type="button"
        onClick={handleSelect}
        aria-label={title}
        className="absolute inset-0 z-0 rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <div className="pointer-events-none relative z-10 flex items-start gap-3">
        <span className="mt-0.5">
          <RunStatusIcon status={run.status} />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <div className="flex min-w-0 items-center gap-2">
            {/* CSS truncation, never a slice: the detail panel and the
                server-side search keep the full message. */}
            <span className="min-w-0 flex-1 truncate text-[13px] font-semibold text-foreground">{title}</span>
            <span className="shrink-0 rounded border border-edge bg-foreground/[0.04] px-1.5 py-0 text-[9px] font-medium uppercase tracking-wide text-muted shadow-elevation-0">
              {typeLabel}
            </span>
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-muted">
            <RunTriggerChip run={run} />
            {(run.agent_name || run.agent_display_name || isHarnessAgentRemoved(run)) && (
              <span className="inline-flex min-w-0 items-center gap-1">
                <Bot className="size-3 shrink-0" />
                <span className="truncate">
                  {agentDisplayName(run.agent_name, agent, t('common.removedAssistant'), run)}
                </span>
              </span>
            )}
            <RunSessionLabel run={run} />
            {elapsed != null && <span className="shrink-0 font-mono">{formatElapsed(elapsed, t)}</span>}
            {run.created_at && (
              <span className="shrink-0">{formatRelativeTime(run.created_at, t, now)}</span>
            )}
          </div>
        </div>
      </div>
    </div>
  );
});

interface RunsListProps {
  runs: HarnessRun[];
  agentsByName: Record<string, VibeAgentBrief>;
  loading: boolean;
  loaded: boolean;
  loadFailed: boolean;
  onRetry: () => void;
  hasStoredRows: boolean;
  selectedId: string | null;
  onSelect: (id: string) => void;
  page: number;
  hasMore: boolean;
  onPageChange: (page: number) => void;
  sliceResetKey: string;
}

const RunsList: React.FC<RunsListProps> = memo(function RunsList({
  runs,
  agentsByName,
  loading,
  loaded,
  loadFailed,
  onRetry,
  hasStoredRows,
  selectedId,
  onSelect,
  page,
  hasMore,
  onPageChange,
  sliceResetKey,
}) {
  const { t } = useTranslation();
  const now = useVisibleNow();
  const selectedIndex = useMemo(
    () => (selectedId ? runs.findIndex((run) => run.id === selectedId) : -1),
    [selectedId, runs],
  );
  const { visibleCount, hasMore: hasMoreSlice, loadMore, sentinelRef } = useIncrementalList(
    runs.length,
    sliceResetKey,
    { minVisibleCount: selectedIndex >= 0 ? selectedIndex + 1 : 0 },
  );
  const visibleRuns = useMemo(() => runs.slice(0, visibleCount), [runs, visibleCount]);

  if (!loaded && loading) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-[13px] text-muted">
        <Loader2 className="size-4 animate-spin" />
        <span>{t('common.loading')}</span>
      </div>
    );
  }
  if (!loaded && loadFailed) {
    return (
      <div
        role="alert"
        className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center"
      >
        <div className="text-[13px] text-muted">{t('waits.loadErrorInitial')}</div>
        <Button type="button" variant="outline" size="xs" onClick={onRetry}>
          {t('common.retry')}
        </Button>
      </div>
    );
  }
  if (runs.length === 0 && !loading) return <EmptyState i18nKey={harnessRunsEmptyStateKey(hasStoredRows)} />;
  return (
    <>
      {visibleRuns.map((run) => (
        <RunRow
          key={run.id}
          run={run}
          agent={agentsByName[run.agent_name ?? '']}
          active={selectedId === run.id}
          now={now}
          onSelect={onSelect}
        />
      ))}
      {hasMoreSlice && (
        <div ref={sentinelRef} className="flex justify-center py-2">
          <Button type="button" variant="outline" size="xs" onClick={loadMore}>
            {t('workbench.inbox.loadMore')}
          </Button>
        </div>
      )}
      <HarnessPager page={page} hasMore={hasMore} onPageChange={onPageChange} />
    </>
  );
});

// The task/watch a run came from, named. Links back to it unless the
// definition was deleted — a run outlives its definition, and the name is still
// worth showing even when there is nothing left to open.
export const RunTriggerChip: React.FC<{ run: HarnessRun }> = memo(function RunTriggerChip({ run }) {
  const { t } = useTranslation();
  if (!run.definition_name && !run.definition_id) return null;
  const label = run.definition_name || run.definition_id || '';
  const linkable = !!run.definition_kind && !run.definition_deleted && !!run.definition_id;
  const body = (
    <>
      {run.definition_kind === 'watch' ? (
        <Eye className="size-3 shrink-0" />
      ) : (
        <Calendar className="size-3 shrink-0" />
      )}
      <span className="max-w-[180px] truncate">{label}</span>
      {run.definition_deleted && <span className="shrink-0">{t('harness.run.definitionDeleted')}</span>}
    </>
  );
  if (!linkable) return <span className="inline-flex min-w-0 items-center gap-1">{body}</span>;
  return (
    <Link
      to={`/harness?tab=${run.definition_kind === 'watch' ? 'watches' : 'tasks'}&definition=${encodeURIComponent(run.definition_id!)}`}
      onClick={(e) => e.stopPropagation()}
      className="pointer-events-auto inline-flex min-w-0 items-center gap-1 text-violet-ink hover:underline"
    >
      {body}
    </Link>
  );
});

// Compact session label for a run row. The row is for scanning; the actionable
// chat link lives in the detail panel's DetailSession.
const RunSessionLabel: React.FC<{ run: HarnessRun }> = memo(function RunSessionLabel({ run }) {
  const { t } = useTranslation();
  const state = harnessSessionState(run, run.session_id);
  if (state === 'none') return null;
  if (state === 'deleted') {
    return (
      <span className="inline-flex min-w-0 items-center gap-1 text-muted/70">
        <MessageSquareOff className="size-3 shrink-0" />
        <span className="truncate">{t('harness.detail.sessionDeleted')}</span>
      </span>
    );
  }
  return (
    <span className="inline-flex min-w-0 items-center gap-1">
      {state === 'workbench' ? (
        <MessageSquare className="size-3 shrink-0" />
      ) : (
        run.session_platform && <PlatformIcon platform={run.session_platform} size={12} />
      )}
      <span className="max-w-[200px] truncate">{run.session_label || run.session_title || '—'}</span>
    </span>
  );
});

interface RunDetailProps {
  run: HarnessRun;
  agent?: VibeAgentBrief;
}

export const RunDetail: React.FC<RunDetailProps> = memo(function RunDetail({ run, agent }) {
  const { t } = useTranslation();
  const typeLabel = runTypeLabel(run.run_type || run.request_type, t);
  const title = runRowTitle(run, typeLabel);
  const runCommandLine = runCommandSnapshotLine(run);
  // New runs notify only on failure, including no-reply messages. Keep historical
  // final-callback state readable without presenting a successful result promise.
  const notifyOnFailure = run.metadata?.callback_mode === 'failure';
  const shownCallbackStatus =
    notifyOnFailure && run.callback_status !== 'sent' && run.callback_status !== 'failed' ? null : run.callback_status;
  const saidTarget = run.said?.session_id
    ? `/chat/${encodeURIComponent(run.said.session_id)}${
        run.said.message_id ? `?msg=${encodeURIComponent(run.said.message_id)}` : ''
      }`
    : null;
  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-start gap-2">
        <span className="mt-0.5">
          <RunStatusIcon status={run.status} />
        </span>
        <span
          className="line-clamp-2 min-w-0 flex-1 break-words text-[13px] font-semibold text-foreground"
          title={title}
        >
          {title}
        </span>
        <span
          className={clsx(
            'shrink-0 rounded border px-2 py-0 text-[9px] font-bold uppercase tracking-wide',
            STATUS_PILL_CLASS[run.status as HarnessRunStatus] ?? 'border-edge bg-foreground/[0.04] text-muted shadow-elevation-0',
          )}
        >
          {runStatusLabel(run.status, t, run.exit_code)}
        </span>
      </div>
      {/* The run id left the row headline (plan §4.1) — it lives here, one
          click from the clipboard, for the ``vibe runs show <id>`` handoff. */}
      <DetailField label={t('harness.detail.id')}>
        <code className="block select-all break-all font-mono text-[11px] text-muted">{run.id}</code>
      </DetailField>
      <DetailField label={t('harness.detail.type')}>
        <span className="text-[12px] text-foreground">{typeLabel}</span>
      </DetailField>
      <DetailField label={t('harness.detail.agent')}>
        {(() => {
          const displayName = agentDisplayName(run.agent_name, agent, t('common.removedAssistant'), run);
          const backendLabel = (run.backend_display_name || run.agent_backend)
            ? harnessBackendLabel(run.agent_backend, agent, t('common.removedAssistant'), run)
            : null;
          const showBackend = Boolean(
            backendLabel && !(isConfiguredAssistantId(run.agent_backend) && backendLabel === displayName),
          );
          return (
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
              <span className="min-w-0 max-w-full truncate text-[12px] text-foreground" title={displayName}>
                {displayName}
              </span>
              {showBackend && backendLabel && (
                <span className="min-w-0 max-w-[180px] truncate font-mono text-[10px] text-muted" title={backendLabel}>
                  {backendLabel}
                </span>
              )}
              {run.model && <span className="font-mono text-[10px] text-muted">{run.model}</span>}
            </div>
          );
        })()}
      </DetailField>
      {(run.definition_name || run.definition_id) && (
        <DetailField label={t('harness.detail.triggeredBy')}>
          <div className="flex min-w-0 items-center text-[12px] text-muted">
            <RunTriggerChip run={run} />
          </div>
        </DetailField>
      )}
      {/* Session + lineage (Part B): the run row already carries these; surface
          them instead of hiding the who-started-whom / where-it-reports story.
          DetailSession owns the four session states, so a deleted session says
          so and an IM session stays deliberately unlinked. */}
      <DetailField label={t('harness.detail.session')}>
        <DetailSession summary={run} sessionId={run.session_id} />
      </DetailField>
      {(run.source_kind || run.source_actor) && (
        <DetailField label={t('harness.detail.source')}>
          <span className="inline-flex min-w-0 flex-wrap items-center gap-1.5 text-[12px] text-foreground">
            {run.source_kind && (
              <span className="rounded border border-edge bg-foreground/[0.04] px-1.5 py-0 font-mono text-[10px] uppercase text-muted shadow-elevation-0">
                {run.source_kind}
              </span>
            )}
            {/* ``source_actor`` is a session id exactly when another agent
                spawned this run; the projection resolves that case, so the
                field says who — not ``ses53w9zb8ba6``. Every other kind
                (parent run, vault request, activity) has no name to look up
                and stays the plain string it is. */}
            {run.source_session ? (
              <DetailSession summary={run.source_session} sessionId={run.source_session_id} />
            ) : (
              run.source_actor && (
                <span className="font-mono text-[11px] text-muted">{run.source_actor}</span>
              )
            )}
          </span>
        </DetailField>
      )}
      {run.parent_run_id && (
        <DetailField label={t('harness.detail.parentRun')}>
          <Link
            to={`/harness?tab=runs&run=${encodeURIComponent(run.parent_run_id)}`}
            className="inline-flex items-center gap-1 font-mono text-[11px] text-violet-ink hover:underline"
          >
            {run.parent_run_id}
            <ArrowUpRight className="size-3" />
          </Link>
        </DetailField>
      )}
      {run.metadata?.no_reply === true && (
        <DetailField label={t('harness.detail.replyPolicy')}>
          <span className="text-[12px] text-foreground">{t('harness.detail.noReply')}</span>
        </DetailField>
      )}
      {run.callback_session_id && (
        <DetailField label={t(notifyOnFailure ? 'harness.detail.notifyOnFailure' : 'harness.detail.callback')}>
          <div className="flex min-w-0 flex-col gap-1">
            {/* Historical callback or internal notice recipient; retain the same Session states. */}
            <DetailSession
              summary={run.callback_session ?? BLANK_SESSION_SUMMARY}
              sessionId={run.callback_session_id}
            />
            {shownCallbackStatus && (
              <span className="w-fit rounded border border-edge bg-foreground/[0.04] px-1.5 py-0 font-mono text-[10px] uppercase text-muted shadow-elevation-0">
                {shownCallbackStatus}
              </span>
            )}
          </div>
          {run.callback_error && (
            <div className="mt-1 rounded-md border border-destructive/40 bg-destructive/[0.06] px-2 py-1 text-[11px] text-destructive-ink">
              {run.callback_error}
            </div>
          )}
        </DetailField>
      )}
      {/* What this run actually executed, read off the run's own snapshot. The
          definition it came from is editable and deletable, so it cannot answer for a
          past execution — only the run can. */}
      {runCommandLine && (
        <DetailField label={t('harness.detail.command')}>
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {runCommandLine}
          </pre>
        </DetailField>
      )}
      {(run.message || run.prompt) && (
        <DetailField label={t('harness.detail.message')}>
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {run.message || run.prompt}
          </pre>
        </DetailField>
      )}
      {run.result_text ? (
        <DetailField label={t('harness.detail.result')}>
          <pre className="max-h-44 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[11px] text-foreground shadow-elevation-0">
            {run.result_text}
          </pre>
        </DetailField>
      ) : saidTarget ? (
        <DetailField label={t('harness.detail.result')}>
          <Link
            to={saidTarget}
            className="flex min-h-11 w-full items-center justify-between gap-2 rounded-lg border border-edge bg-field px-3 py-2 text-[12px] font-medium text-foreground shadow-elevation-0 transition-colors hover:bg-field-hover active:bg-field-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span className="min-w-0 truncate">{t('harness.detail.resultInChat')}</span>
            <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
          </Link>
        </DetailField>
      ) : run.said === null ? (
        <DetailField label={t('harness.detail.result')}>
          <span className="text-[12px] text-muted">{t('harness.detail.resultSaidNothing')}</span>
        </DetailField>
      ) : null}
      {run.error && (
        <DetailField label={t('harness.detail.error')}>
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-destructive/40 bg-destructive/[0.06] p-2 font-mono text-[11px] text-destructive-ink">
            {run.error}
          </pre>
        </DetailField>
      )}
      {run.stdout && (
        <DetailField label="stdout">
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[10px] text-foreground shadow-elevation-0">
            {run.stdout}
          </pre>
        </DetailField>
      )}
      {run.stderr && (
        <DetailField label="stderr">
          <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-md border border-edge bg-surface-3 p-2 font-mono text-[10px] text-foreground shadow-elevation-0">
            {run.stderr}
          </pre>
        </DetailField>
      )}
      <DetailField label={t('harness.detail.timing')}>
        <div className="flex flex-col gap-0.5 font-mono text-[10px] text-muted">
          <span>created {formatLocalDateTime(run.created_at)}</span>
          {run.started_at && <span>started {formatLocalDateTime(run.started_at)}</span>}
          {run.completed_at && <span>completed {formatLocalDateTime(run.completed_at)}</span>}
          {run.exit_code != null && <span>exit_code {run.exit_code}</span>}
          {run.pid != null && <span>pid {run.pid}</span>}
        </div>
      </DetailField>
    </div>
  );
});

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

const STATUS_PILL_CLASS: Record<HarnessRunStatus, string> = {
  queued: 'border-cyan/30 bg-cyan/[0.08] text-cyan-ink',
  running: 'border-violet/30 bg-violet/[0.08] text-violet-ink',
  succeeded: 'border-mint/30 bg-mint/[0.08] text-mint-ink',
  failed: 'border-pink/30 bg-pink/[0.08] text-pink-ink',
  canceled: 'border-border-strong bg-foreground/[0.04] text-muted',
};

const RunStatusIcon: React.FC<{ status: HarnessRunStatus }> = ({ status }) => {
  const cls = 'size-4 shrink-0';
  if (status === 'succeeded') return <CheckCircle2 className={clsx(cls, 'text-mint-ink')} />;
  if (status === 'failed') return <XCircle className={clsx(cls, 'text-pink-ink')} />;
  if (status === 'running') return <Loader2 className={clsx(cls, 'animate-spin text-violet-ink')} />;
  if (status === 'queued') return <Clock className={clsx(cls, 'text-cyan-ink')} />;
  if (status === 'canceled') return <AlertTriangle className={clsx(cls, 'text-muted')} />;
  return <Activity className={clsx(cls, 'text-muted')} />;
};

// The detail-panel counterpart of the row's state dot. Same four words as the
// filter chips, so a row found under 已结束 says 已结束 when opened.
const LifecyclePill: React.FC<{ row: HarnessTask | HarnessWatch }> = ({ row }) => {
  const { t } = useTranslation();
  const state = row.lifecycle_state;
  return (
    <Badge
      variant={state === 'running' ? 'success' : 'secondary'}
      className="shrink-0 font-mono text-[9px] uppercase"
    >
      {state === 'running' ? (
        <span className="size-1.5 rounded-full bg-mint" />
      ) : state === 'paused' ? (
        <PauseCircle className="size-2.5" />
      ) : null}
      {lifecycleLabel(state, row.lifecycle_detail, t)}
    </Badge>
  );
};

function sessionPolicyLabel(policy: string | null | undefined, t: TFunction): string {
  if (policy === 'create_per_run') return t('harness.sessionPolicy.createPerRun');
  if (policy === 'create_once') return t('harness.sessionPolicy.createOnce');
  return t('harness.sessionPolicy.existing');
}

function deliveryLabel(postTo: string | null | undefined, t: TFunction): string {
  if (postTo === 'channel') return t('harness.delivery.channel');
  if (postTo === 'thread') return t('harness.delivery.thread');
  return t('harness.delivery.session');
}

// Agent executor: name + resolved backend·model·effort, with a jump to the
// Agents page. agent_name can be null (the definition inherits the scope /
// global default); model/effort can be null in legacy or partial records.
const DetailAgent: React.FC<{
  agentName: string | null;
  agent?: VibeAgentBrief;
  record?: HarnessAgentRecord;
}> = ({ agentName, agent, record }) => {
  const { t } = useTranslation();
  const rawBackend = agent?.backend ?? record?.agent_backend ?? null;
  const effortMenus = useKnownEffortMenus(rawBackend);
  if (!agentName && !record?.agent_display_name && !isHarnessAgentRemoved(record)) {
    return <span className="text-[12px] text-muted">{t('harness.detail.agentInherit')}</span>;
  }
  const removed = isHarnessAgentRemoved(record);
  const displayName = agentDisplayName(agentName, agent, t('common.removedAssistant'), record);
  const backendLabel = record?.backend_display_name?.trim() && !isConfiguredAssistantId(record.backend_display_name)
    ? record.backend_display_name.trim()
    : agent
      ? isConfiguredAssistantId(agent.backend)
        ? harnessBackendLabel(agent.backend, agent, t('common.removedAssistant'), record)
        : agent.backend
      : record?.agent_backend
        ? harnessBackendLabel(record.agent_backend, undefined, t('common.removedAssistant'), record)
        : null;
  const distinctBackendLabel =
    backendLabel && !(isConfiguredAssistantId(rawBackend) && backendLabel === displayName)
      ? backendLabel
      : null;
  const displayedEffort = displayEffortForMenu(agent?.reasoning_effort, agent?.model, effortMenus);
  const meta = [
    distinctBackendLabel,
    agent?.model,
    displayedEffort ? t('harness.detail.effort', { value: displayedEffort }) : null,
  ]
    .filter(Boolean)
    .join(' · ');
  return (
    <div className="flex min-w-0 items-center gap-2">
      <Bot className="size-3.5 shrink-0 text-violet-ink" />
      <span className="min-w-0 max-w-[55%] truncate text-[12px] font-medium text-foreground" title={displayName}>
        {displayName}
      </span>
      {meta && (
        <span className="min-w-0 flex-1 truncate font-mono text-[10px] text-muted">
          {meta}
        </span>
      )}
      {!agent?.archived && !removed && (
        <Link
          // This opens the agent's definition, so it asks for the Definitions tab
          // explicitly rather than resuming whichever tab was left on.
          to="/agents?tab=definitions"
          className="ml-auto inline-flex shrink-0 items-center gap-0.5 text-[11px] font-medium text-violet-ink hover:underline"
        >
          {t('harness.detail.openInAgents')}
          <ArrowUpRight className="size-3" />
        </Link>
      )}
    </div>
  );
};

// Bound session, in the four states a harness row can be in. A session id that
// no longer resolves says so instead of rendering a raw id that looks like a
// name.
//
// Two independent questions, deliberately answered by two fields:
//   - *how it reads* — ``session_is_workbench`` picks the icon and whether the
//     label is the session title or the IM channel;
//   - *whether it opens* — ``session_openable`` alone, the one predicate the
//     Agents graph and this page now share
//     (``storage/agent_session_rows.py::session_openable_in_chat``).
// They used to be the same field, which is why an IM-bound task rendered a
// title the user could see but not click, even though ``/chat/<id>`` serves it.
export const DetailSession: React.FC<{ summary: HarnessSessionSummary; sessionId: string | null }> = ({
  summary,
  sessionId,
}) => {
  const { t } = useTranslation();
  const state = harnessSessionState(summary, sessionId);
  if (state === 'none') {
    return <span className="text-[12px] text-muted">{t('harness.detail.sessionNone')}</span>;
  }
  if (state === 'deleted') {
    return (
      <div className="flex min-w-0 items-center gap-2">
        <MessageSquareOff className="size-3.5 shrink-0 text-muted" />
        <span className="shrink-0 text-[12px] text-muted">{t('harness.detail.sessionDeleted')}</span>
        <span className="min-w-0 flex-1 truncate font-mono text-[10px] text-muted/70">{sessionId}</span>
      </div>
    );
  }
  const body =
    state === 'workbench' ? (
      <>
        <MessageSquare className="size-3.5 shrink-0 text-cyan-ink" />
        <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-foreground">
          {summary.session_title || sessionId || '—'}
        </span>
      </>
    ) : (
      <>
        {summary.session_platform && <PlatformIcon platform={summary.session_platform} size={14} />}
        <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-foreground">
          {summary.session_label || summary.session_title || sessionId || '—'}
        </span>
        {summary.session_platform && (
          <span className="shrink-0 font-mono text-[10px] uppercase tracking-wide text-muted">
            {summary.session_platform}
          </span>
        )}
      </>
    );
  if (!summary.session_openable || !sessionId) {
    return <div className="flex min-w-0 items-center gap-2">{body}</div>;
  }
  return (
    <Link to={`/chat/${sessionId}`} className="flex min-w-0 items-center gap-2 hover:underline">
      {body}
      <ArrowUpRight className="size-3.5 shrink-0 text-cyan-ink" />
    </Link>
  );
};

interface DetailFieldProps {
  label: string;
  children: React.ReactNode;
}

const DetailField: React.FC<DetailFieldProps> = ({ label, children }) => (
  <div className="flex flex-col gap-1.5">
    <div className="font-mono text-[10px] font-bold uppercase tracking-[0.12em] text-muted">{label}</div>
    <div>{children}</div>
  </div>
);

/** A named group of fields that answer one question, indented under that question.
 *
 * Written for the escalation lane: five fields describing a path that runs on no
 * healthy day, rendered at the same weight as the command and the schedule, said the
 * task's daily work was an Agent turn on Opus. The fields are right (see
 * ``routesSomewhere``) and the fix is not to hide them -- it is to say what they
 * belong to, above them rather than below.
 */
const DetailGroup: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <div className="flex flex-col gap-4 border-l-2 border-border pl-3">
    <div className="font-mono text-[10px] font-bold uppercase tracking-[0.12em] text-muted">{label}</div>
    {children}
  </div>
);

const FailureDetails: React.FC<{
  row: HarnessTask | HarnessWatch;
}> = ({ row }) => {
  const { t } = useTranslation();
  // The mapper uses structured facts only. A stored error without enough
  // structure still proves an unclassified failure, so keep the default copy
  // generic instead of letting raw stderr choose a category.
  const summaryKey = definitionFailureSummaryKey(row, Boolean(row.last_error));
  const circuitPaused = summaryKey === 'harness.failure.circuitPaused';
  const disclosureKey = `${'retry_exit_codes' in row ? 'watch' : 'task'}:${row.id}`;
  if (!summaryKey && !row.last_error) return null;
  return (
    <div className="flex flex-col gap-1.5">
      {summaryKey && (
        <>
          <div className="font-mono text-[10px] font-bold uppercase tracking-[0.12em] text-muted">
            {t(circuitPaused ? 'harness.detail.pauseReason' : 'harness.detail.failureSummary')}
          </div>
          <div
            className={clsx(
              'flex min-w-0 flex-wrap items-center gap-2 text-[12px]',
              circuitPaused ? 'text-amber' : 'text-pink-ink',
            )}
          >
            <span>{t(summaryKey)}</span>
          </div>
        </>
      )}
      {row.last_error && (
        <details
          key={disclosureKey}
          className="group min-w-0 rounded-md border border-edge bg-surface-3 px-2 py-1.5 shadow-elevation-0"
        >
          <summary className="flex cursor-pointer list-none items-center gap-1.5 text-[10px] font-medium uppercase tracking-wide text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
            <ChevronRight aria-hidden className="size-3 shrink-0 transition-transform group-open:rotate-90" />
            {t('harness.detail.technicalDetails')}
          </summary>
          <pre className="mt-2 max-h-32 overflow-auto whitespace-pre-wrap break-words border-t border-border pt-2 font-mono text-[11px] text-muted">
            {row.last_error}
          </pre>
        </details>
      )}
    </div>
  );
};

const EmptyState: React.FC<{ i18nKey: TranslationKey }> = memo(function EmptyState({ i18nKey }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed border-border bg-surface px-6 py-12 text-center">
      <Activity className="size-6 text-muted" />
      <div className="text-[13px] text-muted">{t(i18nKey)}</div>
    </div>
  );
});
