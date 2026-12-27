// Settings › Experimental › Information cocoon › Rewrite log
// Routes:
//   - /settings/experimental/source-filter/log
//   - /settings/experimental/source-filter/log/:entryId
// Desktop renders master-detail (left filterable list, right side-by-side/unified
// compare). Phone renders list on /log and detail on /log/:entryId.
// Entry bodies (original_text / rewritten_text) are held only for the open entry
// and never cached across pages or persisted locally.
import React, { useEffect, useRef, useState } from 'react';
import clsx from 'clsx';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  ArrowLeft,
  ArrowUpRight,
  Info,
  Loader2,
  ShieldAlert,
  Trash2,
} from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import {
  formatRewriteLogBytes,
  SourceFilterApiError,
  sourceFilterApi,
  sourceFilterLogApi,
  type RewriteLogEntry,
  type RewriteLogMetadata,
  type RewriteLogOutcome,
} from './sourceFilterApi';
import {
  RewriteOutcomeBadge,
  SourceFilterDiffView,
  type DiffViewMode,
} from './SourceFilterDiffView';
import {
  formatEffortLabel,
  formatElapsedSeconds,
  formatLogTimestamp,
  formatRewriteNextStep,
  formatRewriteReason,
  toolDisplayLabel,
} from './sourceFilterFormat';

const LOG_BASE_PATH = '/settings/experimental/source-filter/log';
const SOURCE_FILTER_SETTINGS_PATH = '/settings/experimental/source-filter';

type OutcomeFilter = 'all' | 'rewritten' | 'unchanged' | 'failed_blocked' | 'failed_passed';

const FILTER_OPTIONS = [
  { id: 'all', labelKey: 'settings.experimental.sourceFilter.log.filterAll' },
  { id: 'rewritten', labelKey: 'settings.experimental.sourceFilter.log.filterRewritten' },
  { id: 'unchanged', labelKey: 'settings.experimental.sourceFilter.log.filterUnchanged' },
  { id: 'failed_blocked', labelKey: 'settings.experimental.sourceFilter.log.filterFailedBlocked' },
  { id: 'failed_passed', labelKey: 'settings.experimental.sourceFilter.log.filterFailedPassed' },
] as const;

const MetaDot: React.FC = () => (
  <span className="size-1 shrink-0 rounded-full bg-border-strong" aria-hidden="true" />
);

export const SettingsSourceFilterLogPage: React.FC = () => {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const { entryId } = useParams<{ entryId?: string }>();
  const isDesktop = useIsDesktop();

  const [filter, setFilter] = useState<OutcomeFilter>('all');
  const [retryNonce, setRetryNonce] = useState(0);
  const activeFilterRef = useRef<OutcomeFilter>(filter);
  useEffect(() => {
    activeFilterRef.current = filter;
  }, [filter]);
  const [listState, setListState] = useState<{
    filter: OutcomeFilter;
    attempt: number;
    entries: RewriteLogMetadata[];
    nextCursor: string | null;
    summary: { count: number; bytes: number; maxDays: number };
    loaded: boolean;
    error: 'unavailable' | 'failed' | null;
  } | null>(null);
  const [loadingMoreFilter, setLoadingMoreFilter] = useState<OutcomeFilter | null>(null);
  const listControllerRef = useRef<AbortController | null>(null);
  const loadMoreControllerRef = useRef<AbortController | null>(null);
  const detailControllerRef = useRef<AbortController | null>(null);
  const listEpochRef = useRef(0);
  const loadingMore = loadingMoreFilter === filter;

  const [sessionTitles, setSessionTitles] = useState<Record<string, string>>({});
  const [unavailableSessions, setUnavailableSessions] = useState<Record<string, boolean>>({});
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detailState, setDetailState] = useState<{
    id: string;
    entry: RewriteLogEntry | null;
    error: 'not_found' | 'unavailable' | 'failed' | null;
  } | null>(null);
  const [chosenViewMode, setChosenViewMode] = useState<DiffViewMode | null>(null);
  const [deletingOne, setDeletingOne] = useState(false);
  const [clearConfirmOpen, setClearConfirmOpen] = useState(false);
  const [clearingAll, setClearingAll] = useState(false);
  const [clearError, setClearError] = useState(false);

  const entries = listState?.filter === filter ? listState.entries : [];
  const nextCursor = listState?.filter === filter ? listState.nextCursor : null;
  const summary = listState?.summary ?? { count: 0, bytes: 0, maxDays: 7 };
  const listLoaded = listState?.filter === filter ? listState.loaded : false;
  const listLoading = listState?.filter !== filter || listState?.attempt !== retryNonce;
  const listError = listState?.filter === filter && listState?.attempt === retryNonce ? listState.error : null;

  const viewMode: DiffViewMode = (() => {
    if (chosenViewMode) {
      if (!isDesktop && chosenViewMode === 'side_by_side') return 'unified';
      return chosenViewMode;
    }
    return isDesktop ? 'side_by_side' : 'unified';
  })();

  // Best-effort session title map from currently selected sessions.
  useEffect(() => {
    let active = true;
    void sourceFilterApi
      .get()
      .then((status) => {
        if (!active) return;
        const map: Record<string, string> = {};
        const gone: Record<string, boolean> = {};
        for (const session of status.selected_sessions) {
          if (session.title) map[session.id] = session.title;
          if (session.status === 'unavailable') gone[session.id] = true;
        }
        setSessionTitles(map);
        setUnavailableSessions(gone);
      })
      .catch(() => undefined);
    return () => { active = false; };
  }, []);

  useEffect(() => {
    listControllerRef.current?.abort();
    loadMoreControllerRef.current?.abort();
    loadMoreControllerRef.current = null;
    const controller = new AbortController();
    listControllerRef.current = controller;
    const epoch = ++listEpochRef.current;
    void sourceFilterLogApi
      .list({
        outcome: filter === 'all' ? undefined : (filter as RewriteLogOutcome),
        limit: 50,
        signal: controller.signal,
      })
      .then((page) => {
        if (controller.signal.aborted || epoch !== listEpochRef.current) return;
        setListState({
          filter,
          attempt: retryNonce,
          entries: page.entries,
          nextCursor: page.next_cursor,
          summary: { count: page.count, bytes: page.bytes, maxDays: page.max_days },
          loaded: true,
          error: null,
        });
      })
      .catch((cause) => {
        if (controller.signal.aborted || epoch !== listEpochRef.current) return;
        const refused = isAuthorizationRefusal(cause);
        const error = cause instanceof SourceFilterApiError && cause.status === 503
          ? 'unavailable'
          : 'failed';
        setListState((prev) => {
          const keepPrior = !refused && prev !== null && prev.filter === filter && prev.loaded;
          return {
            filter,
            attempt: retryNonce,
            entries: keepPrior ? prev.entries : [],
            nextCursor: keepPrior ? prev.nextCursor : null,
            summary: keepPrior ? prev.summary : { count: 0, bytes: 0, maxDays: 7 },
            loaded: keepPrior,
            error,
          };
        });
      });
    return () => {
      controller.abort();
      if (listControllerRef.current === controller) listControllerRef.current = null;
      loadMoreControllerRef.current?.abort();
      loadMoreControllerRef.current = null;
    };
  }, [filter, retryNonce]);

  const handleLoadMore = () => {
    if (!nextCursor || loadingMore || listLoading || clearingAll) return;
    loadMoreControllerRef.current?.abort();
    const controller = new AbortController();
    loadMoreControllerRef.current = controller;
    const targetFilter = filter;
    const epoch = listEpochRef.current;
    setLoadingMoreFilter(targetFilter);
    void sourceFilterLogApi
      .list({
        outcome: targetFilter === 'all' ? undefined : (targetFilter as RewriteLogOutcome),
        limit: 50,
        cursor: nextCursor,
        signal: controller.signal,
      })
      .then((page) => {
        if (controller.signal.aborted || epoch !== listEpochRef.current) return;
        setListState((prev) => ({
          filter: targetFilter,
          attempt: prev?.attempt ?? retryNonce,
          entries: prev?.filter === targetFilter ? [...prev.entries, ...page.entries] : page.entries,
          nextCursor: page.next_cursor,
          summary: { count: page.count, bytes: page.bytes, maxDays: page.max_days },
          loaded: true,
          error: null,
        }));
      })
      .catch(() => undefined)
      .finally(() => {
        if (loadMoreControllerRef.current === controller) {
          loadMoreControllerRef.current = null;
          setLoadingMoreFilter((prev) => (prev === targetFilter ? null : prev));
        }
      });
  };

  const handleSelectFilter = (nextFilter: OutcomeFilter) => {
    if (nextFilter === filter) return;
    loadMoreControllerRef.current?.abort();
    loadMoreControllerRef.current = null;
    setLoadingMoreFilter(null);
    setFilter(nextFilter);
  };

  // Determine the active entry id to fetch detail for.
  const activeDetailId = isDesktop
    ? (selectedId ?? entryId ?? entries[0]?.id ?? null)
    : (entryId ?? null);
  const activeDetailIdRef = useRef<string | null>(null);
  useEffect(() => {
    activeDetailIdRef.current = activeDetailId;
  }, [activeDetailId]);

  useEffect(() => {
    if (!activeDetailId) return;
    detailControllerRef.current?.abort();
    const controller = new AbortController();
    detailControllerRef.current = controller;
    void sourceFilterLogApi
      .detail(activeDetailId, controller.signal)
      .then((entry) => {
        if (controller.signal.aborted) return;
        setDetailState({ id: activeDetailId, entry, error: null });
      })
      .catch((cause) => {
        if (controller.signal.aborted) return;
        const error = cause instanceof SourceFilterApiError && cause.status === 404
          ? 'not_found'
          : cause instanceof SourceFilterApiError && cause.status === 503
            ? 'unavailable'
            : 'failed';
        setDetailState({ id: activeDetailId, entry: null, error });
      });
    return () => {
      controller.abort();
      if (detailControllerRef.current === controller) detailControllerRef.current = null;
    };
  }, [activeDetailId]);

  const detailLoading = Boolean(activeDetailId && detailState?.id !== activeDetailId);
  const detail = activeDetailId && detailState?.id === activeDetailId ? detailState.entry : null;
  const detailError = activeDetailId && detailState?.id === activeDetailId ? detailState.error : null;

  const handleSelectRow = (id: string) => {
    setSelectedId(id);
    if (!isDesktop) {
      navigate(`${LOG_BASE_PATH}/${encodeURIComponent(id)}`);
    }
  };

  const handleDeleteCurrent = async () => {
    if (!detail || deletingOne) return;
    const deletedId = detail.id;
    setDeletingOne(true);
    try {
      await sourceFilterLogApi.deleteOne(deletedId);
      setListState((prev) => (prev ? {
        ...prev,
        entries: prev.entries.filter((item) => item.id !== deletedId),
        summary: { ...prev.summary, count: Math.max(0, prev.summary.count - 1) },
      } : prev));
      setDetailState((prev) => (prev?.id === deletedId ? null : prev));
      setSelectedId((prev) => (prev === deletedId ? null : prev));
      if (activeDetailIdRef.current === deletedId && (entryId === deletedId || !isDesktop)) {
        navigate(LOG_BASE_PATH, { replace: true });
      }
    } catch {
      if (activeDetailIdRef.current === deletedId) {
        setDetailState({ id: deletedId, entry: detail, error: 'failed' });
      }
    } finally {
      setDeletingOne(false);
    }
  };

  const retirePendingLogRequests = () => {
    listEpochRef.current += 1;
    listControllerRef.current?.abort();
    listControllerRef.current = null;
    loadMoreControllerRef.current?.abort();
    loadMoreControllerRef.current = null;
    detailControllerRef.current?.abort();
    detailControllerRef.current = null;
    setLoadingMoreFilter(null);
  };

  const handleConfirmClearAll = async () => {
    setClearingAll(true);
    setClearError(false);
    try {
      await sourceFilterLogApi.clearAll();
      retirePendingLogRequests();
      setListState((prev) => ({
        filter: activeFilterRef.current,
        attempt: prev?.attempt ?? retryNonce,
        entries: [],
        nextCursor: null,
        summary: { count: 0, bytes: 0, maxDays: prev?.summary.maxDays ?? summary.maxDays },
        loaded: true,
        error: null,
      }));
      setSelectedId(null);
      setDetailState(null);
      setClearConfirmOpen(false);
      if (entryId) navigate(LOG_BASE_PATH, { replace: true });
    } catch {
      setClearError(true);
    } finally {
      setClearingAll(false);
    }
  };

  const renderDetailPane = () => {
    if (detailLoading) {
      return (
        <div className="flex min-h-[260px] items-center justify-center gap-2 rounded-2xl border border-border bg-surface text-[13px] text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.log.loadingDetail')}</span>
        </div>
      );
    }

    if (detailError) {
      const msgKey = detailError === 'not_found'
        ? 'settings.experimental.sourceFilter.log.notFound'
        : detailError === 'unavailable'
          ? 'settings.experimental.sourceFilter.errors.source_filter_log_unavailable'
          : 'settings.experimental.sourceFilter.log.loadFailed';
      return (
        <div className="flex min-h-[220px] flex-col items-center justify-center gap-2 rounded-2xl border border-border bg-surface px-6 py-8 text-center">
          <AlertCircle className="size-5 text-destructive-ink" aria-hidden="true" />
          <p className="text-[13px] text-muted">{t(msgKey)}</p>
        </div>
      );
    }

    if (!detail) {
      return (
        <div className="flex min-h-[260px] items-center justify-center rounded-2xl border border-dashed border-border bg-surface/60 px-6 text-center text-[13px] text-muted">
          {t('settings.experimental.sourceFilter.log.selectPrompt')}
        </div>
      );
    }

    const sessionTitle = sessionTitles[detail.session_id] ?? detail.session_id;
    const sessionUnavailable = Boolean(unavailableSessions[detail.session_id] || !detail.session_id.trim());
    const localizedEffort = formatEffortLabel(detail.effort, t);
    const nextStepText = formatRewriteNextStep(detail.reason, t);
    const isFailed = detail.outcome === 'failed_blocked' || detail.outcome === 'failed_passed';
    const isUnchanged = detail.outcome === 'unchanged';

    const viewTabs = isDesktop
      ? ([
        { id: 'side_by_side', labelKey: 'settings.experimental.sourceFilter.log.viewSideBySide' },
        { id: 'unified', labelKey: 'settings.experimental.sourceFilter.log.viewUnified' },
        { id: 'before', labelKey: 'settings.experimental.sourceFilter.log.viewBefore' },
        { id: 'after', labelKey: 'settings.experimental.sourceFilter.log.viewAfter' },
      ] as const)
      : ([
        { id: 'unified', labelKey: 'settings.experimental.sourceFilter.log.viewUnified' },
        { id: 'before', labelKey: 'settings.experimental.sourceFilter.log.viewBefore' },
        { id: 'after', labelKey: 'settings.experimental.sourceFilter.log.viewAfter' },
      ] as const);

    return (
      <div className="space-y-4">
        {/* Meta card */}
        <div className="rounded-2xl border border-border bg-surface px-4 py-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[13px]">
              <span className="rounded-md bg-wash px-2 py-0.5 text-[12px] font-semibold text-foreground">
                {toolDisplayLabel(detail.tool, t)}
              </span>
              {sessionUnavailable ? (
                <span className="inline-flex min-h-8 items-center font-medium text-muted">
                  <span className="truncate">
                    {t('settings.experimental.sourceFilter.log.sessionLabel', { title: sessionTitle })}
                  </span>
                </span>
              ) : (
                <Link
                  to={`/chat/${encodeURIComponent(detail.session_id)}`}
                  className="inline-flex min-h-8 items-center gap-1 font-medium text-mint-ink hover:underline"
                >
                  <span className="truncate">
                    {t('settings.experimental.sourceFilter.log.sessionLabel', { title: sessionTitle })}
                  </span>
                  <ArrowUpRight className="size-3.5 shrink-0" aria-hidden="true" />
                </Link>
              )}
            </div>
            <RewriteOutcomeBadge outcome={detail.outcome} />
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[12px] text-muted">
            <span>{formatLogTimestamp(detail.created_at, i18n.language)}</span>
            <MetaDot />
            <span className="font-mono">{detail.model}</span>
            {localizedEffort && (
              <>
                <MetaDot />
                <span>{localizedEffort}</span>
              </>
            )}
            <MetaDot />
            <span>{formatElapsedSeconds(detail.elapsed_ms, t, 'long')}</span>
          </div>
        </div>

        {detail.truncated && (
          <div className="flex items-start gap-2 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[12.5px] text-gold-ink">
            <Info className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{t('settings.experimental.sourceFilter.log.truncatedNote')}</span>
          </div>
        )}

        {/* Body */}
        {isFailed ? (
          <div className={clsx('grid gap-4', isDesktop ? 'grid-cols-[minmax(0,1.25fr)_minmax(260px,0.75fr)] items-start' : 'grid-cols-1')}>
            <div className="space-y-2">
              <div className="text-[12px] font-semibold text-muted">
                {t('settings.experimental.sourceFilter.log.viewBefore')}
              </div>
              <SourceFilterDiffView
                beforeText={detail.original_text}
                afterText={null}
                mode="before"
              />
            </div>
            <div
              role="status"
              className={clsx(
                'rounded-2xl border p-4 text-[13px] leading-relaxed',
                detail.outcome === 'failed_blocked'
                  ? 'border-destructive/35 bg-destructive/10 text-destructive-ink'
                  : 'border-gold/40 bg-gold/10 text-gold-ink',
              )}
            >
              <div className="mb-2 flex items-center gap-2 font-semibold">
                <ShieldAlert className="size-4 shrink-0" aria-hidden="true" />
                <span>{t(`settings.experimental.sourceFilter.log.outcome.${detail.outcome}`)}</span>
              </div>
              <p>{formatRewriteReason(detail.outcome, detail.reason, t)}</p>
              {nextStepText && (
                <p className="mt-2 text-[12.5px] opacity-90">{nextStepText}</p>
              )}
            </div>
          </div>
        ) : isUnchanged ? (
          <div className="space-y-3">
            <div className="flex items-start gap-2 rounded-xl border border-border bg-wash/50 px-3.5 py-2.5 text-[12.5px] text-muted">
              <Info className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.log.unchangedBanner')}</span>
            </div>
            <SourceFilterDiffView
              beforeText={detail.original_text}
              afterText={null}
              mode="before"
            />
          </div>
        ) : (
          <div className="space-y-3">
            <div
              role="tablist"
              aria-label={t('settings.experimental.sourceFilter.log.title')}
              className="inline-flex rounded-xl border border-border bg-wash/60 p-1"
            >
              {viewTabs.map((tab) => {
                const active = viewMode === tab.id;
                return (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setChosenViewMode(tab.id)}
                    className={clsx(
                      'min-h-9 rounded-lg px-3 text-[12.5px] font-medium transition',
                      active
                        ? 'bg-surface text-foreground shadow-sm'
                        : 'text-muted hover:text-foreground',
                    )}
                  >
                    {t(tab.labelKey)}
                  </button>
                );
              })}
            </div>
            <SourceFilterDiffView
              beforeText={detail.original_text}
              afterText={detail.rewritten_text}
              mode={viewMode}
            />
          </div>
        )}

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3 text-[12px] text-muted">
          <span>
            {t('settings.experimental.sourceFilter.log.retentionFooter', { days: summary.maxDays })}
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={deletingOne}
            onClick={() => void handleDeleteCurrent()}
            className="min-h-10 gap-1.5 rounded-xl text-destructive-ink hover:bg-destructive/10 hover:text-destructive-ink"
          >
            <Trash2 className="size-3.5" aria-hidden="true" />
            <span>
              {deletingOne
                ? t('settings.experimental.sourceFilter.log.deleting')
                : t('settings.experimental.sourceFilter.log.deleteOne')}
            </span>
          </Button>
        </div>
      </div>
    );
  };

  const honestLimitBanner = (
    <p className="flex items-start gap-2 rounded-xl border border-border/70 bg-wash/35 px-3.5 py-2.5 text-[12px] leading-relaxed text-muted">
      <Info className="mt-0.5 size-3.5 shrink-0 text-muted" aria-hidden="true" />
      <span>{t('settings.experimental.sourceFilter.simple.honestLimit')}</span>
    </p>
  );

  // Phone detail-only screen when viewing /log/:entryId on mobile.
  if (!isDesktop && entryId) {
    return (
      <div className="flex flex-col gap-4">
        <Link
          to={LOG_BASE_PATH}
          className="inline-flex min-h-10 w-fit items-center gap-1.5 text-[13px] font-medium text-muted hover:text-foreground"
        >
          <ArrowLeft className="size-4" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.log.backToList')}</span>
        </Link>
        {honestLimitBanner}
        {renderDetailPane()}
      </div>
    );
  }

  const summaryText = listError === 'unavailable'
    ? t('settings.experimental.sourceFilter.log.summaryUnavailable')
    : !listLoaded
      ? null
      : summary.count > 0
        ? t('settings.experimental.sourceFilter.log.summaryFull', {
          count: summary.count,
          bytes: formatRewriteLogBytes(summary.bytes),
          days: summary.maxDays,
        })
        : t('settings.experimental.sourceFilter.log.summaryEmpty');

  const listColumn = (
    <div className="flex min-w-0 flex-col gap-3">
      {/* Filter chips */}
      <div className="flex flex-wrap gap-1.5" role="tablist" aria-label={t('settings.experimental.sourceFilter.log.title')}>
        {FILTER_OPTIONS.map((item) => {
          const active = filter === item.id;
          return (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => handleSelectFilter(item.id)}
              className={clsx(
                'min-h-9 rounded-full border px-3 text-[12px] font-medium transition',
                active
                  ? 'border-mint-border bg-mint-soft text-mint-ink'
                  : 'border-border bg-surface text-muted hover:text-foreground',
              )}
            >
              {t(item.labelKey)}
            </button>
          );
        })}
      </div>

      {listError && listLoaded ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-[12.5px] text-destructive-ink"
        >
          <span className="flex items-center gap-2">
            <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
            <span>{t('waits.loadError')}</span>
          </span>
          <Button type="button" variant="outline" size="xs" onClick={() => setRetryNonce((n) => n + 1)}>
            {t('common.retry')}
          </Button>
        </div>
      ) : null}

      {listError && !listLoaded ? (
        <div className="flex flex-col items-start gap-2.5 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-3 text-[12.5px] text-destructive-ink">
          <div role="alert" className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>
              {t(
                listError === 'unavailable'
                  ? 'settings.experimental.sourceFilter.errors.source_filter_log_unavailable'
                  : 'settings.experimental.sourceFilter.log.loadFailed',
              )}
            </span>
          </div>
          <Button type="button" variant="outline" size="xs" onClick={() => setRetryNonce((n) => n + 1)}>
            {t('common.retry')}
          </Button>
        </div>
      ) : listLoading && !listLoaded ? (
        <div className="flex items-center justify-center gap-2 rounded-2xl border border-border bg-surface py-10 text-[12.5px] text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.log.loadingDetail')}</span>
        </div>
      ) : entries.length === 0 ? (
        <p className="rounded-2xl border border-dashed border-border bg-surface px-4 py-8 text-center text-[12.5px] leading-relaxed text-muted">
          {filter === 'all'
            ? t('settings.experimental.sourceFilter.log.emptyList')
            : t('settings.experimental.sourceFilter.log.emptyFilter')}
        </p>
      ) : (
        <div className="space-y-2.5">
          <div className="divide-y divide-border/70 overflow-hidden rounded-2xl border border-border bg-surface">
            {entries.map((entry) => {
              const active = isDesktop && entry.id === activeDetailId;
              const sessionTitle = sessionTitles[entry.session_id] ?? entry.session_id;
              return (
                <button
                  key={entry.id}
                  type="button"
                  onClick={() => handleSelectRow(entry.id)}
                  className={clsx(
                    'flex min-h-[60px] w-full items-center justify-between gap-2.5 px-3.5 py-2.5 text-left transition',
                    active ? 'bg-mint-soft/55' : 'hover:bg-wash/50',
                  )}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="shrink-0 rounded bg-wash px-1.5 py-0.5 text-[11px] font-medium text-foreground">
                        {toolDisplayLabel(entry.tool, t)}
                      </span>
                      <span className="truncate text-[13px] font-medium text-foreground">
                        {sessionTitle}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-nowrap items-center gap-x-2 text-[11.5px] text-muted">
                      <span className="shrink-0 whitespace-nowrap">{formatLogTimestamp(entry.created_at, i18n.language)}</span>
                      <MetaDot />
                      <span className="min-w-0 truncate">{entry.model}</span>
                      <MetaDot />
                      <span className="shrink-0 whitespace-nowrap">{formatElapsedSeconds(entry.elapsed_ms, t, 'short')}</span>
                    </div>
                  </div>
                  <RewriteOutcomeBadge outcome={entry.outcome} compact />
                </button>
              );
            })}
          </div>

          {nextCursor && (
            <Button
              type="button"
              variant="outline"
              disabled={loadingMore || listLoading}
              onClick={handleLoadMore}
              className="min-h-10 w-full rounded-xl"
            >
              {loadingMore
                ? <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                : t('settings.experimental.sourceFilter.log.loadMore')}
            </Button>
          )}
        </div>
      )}
    </div>
  );

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <Link
            to={SOURCE_FILTER_SETTINGS_PATH}
            className="inline-flex items-center gap-1.5 text-[12px] font-medium text-muted hover:text-foreground"
          >
            <ArrowLeft className="size-3.5" aria-hidden="true" />
            <span>{t('settings.experimental.sourceFilter.log.backToSettings')}</span>
          </Link>
          <h1 className="text-[20px] font-semibold tracking-tight text-foreground">
            {t('settings.experimental.sourceFilter.log.title')}
          </h1>
          <p className="text-[12.5px] text-muted">{summaryText}</p>
        </div>

        <Button
          type="button"
          variant="outline"
          disabled={clearingAll || (summary.count === 0 && summary.bytes === 0 && listError !== 'unavailable')}
          onClick={() => {
            setClearError(false);
            setClearConfirmOpen(true);
          }}
          className="min-h-10 gap-1.5 rounded-xl px-3.5"
        >
          <Trash2 className="size-4" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.log.clear')}</span>
        </Button>
      </div>

      {honestLimitBanner}

      {isDesktop ? (
        <div className="grid grid-cols-[minmax(300px,360px)_minmax(0,1fr)] items-start gap-6">
          {listColumn}
          <div className="min-w-0">{renderDetailPane()}</div>
        </div>
      ) : (
        listColumn
      )}

      <Dialog
        open={clearConfirmOpen}
        onOpenChange={(open) => {
          setClearConfirmOpen(open);
          if (!open) setClearError(false);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('settings.experimental.sourceFilter.log.clearConfirmTitle')}</DialogTitle>
            <DialogDescription>
              {summary.count > 0
                ? t('settings.experimental.sourceFilter.log.clearConfirmBody', { count: summary.count })
                : t('settings.experimental.sourceFilter.log.clearConfirmBodyRetained')}
            </DialogDescription>
          </DialogHeader>
          {clearError && (
            <p role="alert" className="text-[12.5px] text-destructive-ink">
              {t('settings.experimental.sourceFilter.log.clearFailed')}
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={clearingAll}
              onClick={() => {
                setClearError(false);
                setClearConfirmOpen(false);
              }}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={clearingAll}
              onClick={() => void handleConfirmClearAll()}
            >
              {clearingAll
                ? t('settings.experimental.sourceFilter.log.clearing')
                : t('settings.experimental.sourceFilter.log.clearConfirmAction')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
};
