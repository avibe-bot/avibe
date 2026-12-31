import type { ReactNode, RefObject } from 'react';
import { ChevronDown, Filter, Loader2, Plus, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { HarnessWaitCounts, HarnessWaitGroup } from '../../../context/ApiContext';
import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { useSkeletonHandover } from '@/components/ui/skeleton-handover';
import { Switch } from '@/components/ui/switch';
import { cn } from '@/lib/utils';
import {
  WAIT_GROUPS,
  waitGroupLabel,
  waitKindLabel,
  type WaitRowViewModel,
} from './waitsModel';
import { HarnessRowActions } from '../HarnessRowActions';
import { PageBackLink } from '../PageBackLink';
import { WaitGroupCard, WaitRowItem, WaitValueRow } from './WaitsPrimitives';

export interface WaitsPageViewProps {
  rows: readonly WaitRowViewModel[];
  counts: HarnessWaitCounts;
  group: HarnessWaitGroup;
  onGroupChange: (group: HarnessWaitGroup) => void;
  search: string;
  onSearchChange: (value: string) => void;
  /** The way back to the page above, at every width: 通讯录 (`/contacts`), or the partner's card it was opened from. */
  backTo?: string | null;
  /** Where the way back leads, when not to 通讯录 itself: the partner whose card it was opened from. */
  backLabel?: string | null;
  /** Active owner/session scope label when ?owner= or ?session= is set. */
  ownerFilterLabel?: string | null;
  onClearOwnerFilter?: () => void;
  /** True while the first server answer is still in flight (shows skeleton). */
  initialLoading?: boolean;
  /** True only after at least one list read has succeeded (prevents false empty/grey state on first-read error). */
  hasLoadedOnce?: boolean;
  /** Error message while keeping previously loaded rows visible (or standalone on initial failure). */
  error?: string | null;
  onRetry?: () => void;
  /** Load-more pagination (matches TopicsPlacePage). */
  hasMore: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
  loadMoreSentinelRef?: RefObject<HTMLDivElement | null>;
  /** Selected row key (`task:<id>` or `watch:<id>`). */
  selectedKey?: string | null;
  onSelect: (kind: 'task' | 'watch', id: string) => void;
  /** Pause or go on, and delete, on the row itself; absent for a reader who may not. */
  onRowPause?: (row: WaitRowViewModel) => void;
  onRowDelete?: (row: WaitRowViewModel) => void;
  /** The rows (`task:<id>`) whose change is out. */
  pendingKeys?: ReadonlySet<string>;
  /** Opened detail element (rendered on the right on desktop, full screen on phone). */
  detail?: ReactNode;
  /** Create button action (omitted if viewer cannot create). */
  onOpenCreate?: () => void;
  /** Runs history row link/action. */
  runsTo?: string;
  onOpenRuns?: () => void;
  /** Global background-work banner toggle (same switch as today's Harness page). */
  bannerEnabled: boolean;
  bannerPending?: boolean;
  canManageBanner: boolean;
  onToggleBanner: (next: boolean) => void;
  /** Pointer/touch hold handlers so rows never shift under a pointer or finger. */
  onListPointerEnter?: () => void;
  onListPointerMove?: () => void;
  onListPointerLeave?: () => void;
  onListPointerDown?: () => void;
  onListPointerUp?: () => void;
}

function WaitsListSkeleton() {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer
      label={t('common.loading')}
      className="divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
    >
      {[1, 2, 3, 4, 5, 6].map((idx) => (
        <div key={idx} className="flex items-center gap-3 px-3.5 py-2.5">
          <Skeleton className="size-5 rounded-full" />
          <div className="flex min-w-0 flex-1 flex-col gap-1.5">
            <Skeleton className="h-4 w-48" />
            <Skeleton className="h-3 w-32" />
          </div>
          <Skeleton className="size-6 rounded-full" />
        </div>
      ))}
    </SkeletonShimmer>
  );
}

/** What a group with nothing in it says. Without problems its tab cannot be chosen. */
const EMPTY_GROUP = {
  waiting: 'waits.emptyWaiting',
  problem: null,
  paused: 'waits.emptyPaused',
  finished: 'waits.emptyFinished',
} as const satisfies Record<HarnessWaitGroup, string | null>;

export function WaitsPageView({
  rows,
  counts,
  group,
  onGroupChange,
  search,
  onSearchChange,
  backTo = '/contacts',
  backLabel = null,
  ownerFilterLabel = null,
  onClearOwnerFilter,
  initialLoading = false,
  hasLoadedOnce = !initialLoading,
  error = null,
  onRetry,
  hasMore,
  loadingMore = false,
  onLoadMore,
  loadMoreSentinelRef,
  selectedKey = null,
  onSelect,
  onRowPause,
  onRowDelete,
  pendingKeys,
  detail = null,
  onOpenCreate,
  runsTo = '/harness?tab=runs',
  onOpenRuns,
  bannerEnabled,
  bannerPending = false,
  canManageBanner,
  onToggleBanner,
  onListPointerEnter,
  onListPointerMove,
  onListPointerLeave,
  onListPointerDown,
  onListPointerUp,
}: WaitsPageViewProps) {
  const { t } = useTranslation();
  const hasDetail = Boolean(detail);
  const handoverClass = useSkeletonHandover(initialLoading);
  const totalAcrossGroups = counts.waiting + counts.problem + counts.paused + counts.finished;
  const hasActiveFilter = Boolean(search.trim() || ownerFilterLabel);
  const isTrulyEmpty =
    !initialLoading && hasLoadedOnce && rows.length === 0 && totalAcrossGroups === 0 && !hasActiveFilter;
  const commandLabel = t('harness.taskKind.command');

  const listColumn = (
    <div className="flex min-w-0 flex-col gap-4">
      {/* Phone back link to 通讯录 (matches PartnerCardView in #6282) */}
      {backTo ? <PageBackLink to={backTo}>{backLabel ?? t('waits.backToContacts')}</PageBackLink> : null}

      {/* Header */}
      <div className="flex items-start gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <h1 className="text-2xl font-bold leading-tight text-foreground">{t('waits.title')}</h1>
          <p className="text-sm leading-relaxed text-muted">{t('waits.subtitle')}</p>
        </div>
        {onOpenCreate ? (
          <Button type="button" variant="secondary" size="xs" onClick={onOpenCreate} className="shrink-0">
            <Plus />
            {t('harness.create')}
          </Button>
        ) : null}
      </div>

      {/* Search */}
      <SearchBox
        value={search}
        onValueChange={onSearchChange}
        placeholder={t('harness.searchPlaceholder')}
        clearOnEscape
        className="h-10 rounded-lg border-transparent"
      />

      {/* Group filter + optional owner filter chip */}
      <div className="flex flex-wrap items-center gap-2">
        <div
          role="tablist"
          aria-label={t('waits.title')}
          className="flex max-w-full gap-1 self-start overflow-x-auto rounded-lg border border-edge bg-surface p-1 shadow-elevation-0"
        >
          {WAIT_GROUPS.map((item) => {
            const active = group === item;
            // Never grey out 出了问题 before any read has succeeded.
            const problemEmpty =
              item === 'problem' && !initialLoading && hasLoadedOnce && counts.problem === 0 && !active;
            return (
              <button
                key={item}
                type="button"
                role="tab"
                aria-selected={active}
                disabled={problemEmpty}
                onClick={() => onGroupChange(item)}
                className={cn(
                  'shrink-0 whitespace-nowrap rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  active
                    ? 'bg-mint-soft text-mint-ink'
                    : problemEmpty
                      ? 'cursor-default text-muted/45'
                      : 'text-muted hover:text-foreground',
                )}
              >
                {waitGroupLabel(item, t)}
                {hasLoadedOnce ? (
                  <span className={cn('ml-1 tabular-nums', active ? 'text-mint-ink/70' : 'text-muted/70')}>{counts[item]}</span>
                ) : null}
              </button>
            );
          })}
        </div>

        {ownerFilterLabel ? (
          <span className="inline-flex items-center gap-1.5 rounded-full border border-edge bg-field py-1 pl-2.5 pr-1.5 text-xs font-medium text-foreground">
            <Filter aria-hidden="true" className="size-3 shrink-0 text-muted" />
            <span className="max-w-[180px] truncate">
              {t('waits.ownerFilter.chip', { name: ownerFilterLabel })}
            </span>
            {onClearOwnerFilter ? (
              <button
                type="button"
                onClick={onClearOwnerFilter}
                aria-label={t('waits.ownerFilter.clear')}
                title={t('waits.ownerFilter.clear')}
                className="rounded-full p-0.5 text-muted transition-colors hover:bg-foreground/[0.06] hover:text-foreground"
              >
                <X className="size-3" />
              </button>
            ) : null}
          </span>
        ) : null}
      </div>

      {/* Inline error (standalone on first-load failure; banner keeping previous rows on refresh failure) */}
      {error ? (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink"
        >
          <span>{error}</span>
          {onRetry ? (
            <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
              {t('waits.action.retry')}
            </Button>
          ) : null}
        </div>
      ) : null}

      {/* Rows / Skeleton / Empty (nothing rendered below error when nothing has ever been loaded) */}
      {initialLoading ? (
        <WaitsListSkeleton />
      ) : !hasLoadedOnce ? null : rows.length > 0 ? (
        <div
          className={cn('flex flex-col gap-2', handoverClass)}
          onPointerEnter={onListPointerEnter}
          onPointerMove={onListPointerMove}
          onPointerLeave={onListPointerLeave}
          onPointerDown={onListPointerDown}
          onPointerUp={onListPointerUp}
          onPointerCancel={onListPointerUp}
        >
          <WaitGroupCard>
            {rows.map((row) => (
              <WaitRowItem
                key={row.key}
                row={row}
                kindLabel={waitKindLabel(row.kind, t)}
                commandLabel={commandLabel}
                selected={selectedKey === row.key}
                onSelect={onSelect}
                actions={onRowDelete ? (
                  <HarnessRowActions
                    enabled={row.pauseAction !== 'resume'}
                    pending={pendingKeys?.has(row.key) ?? false}
                    onToggle={row.pauseAction && onRowPause ? () => onRowPause(row) : undefined}
                    onDelete={() => onRowDelete(row)}
                  />
                ) : undefined}
              />
            ))}
            {hasMore ? (
              <div ref={loadMoreSentinelRef}>
                <button
                  type="button"
                  disabled={loadingMore}
                  onClick={onLoadMore}
                  className="flex w-full items-center justify-center gap-1.5 rounded-[inherit] px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-default disabled:opacity-50"
                >
                  {loadingMore ? (
                    <Loader2 aria-hidden="true" className="size-3.5 animate-spin" />
                  ) : (
                    <ChevronDown aria-hidden="true" className="pointer-events-none size-3.5" />
                  )}
                  <span className="pointer-events-none">{t('projects.loadMore')}</span>
                </button>
              </div>
            ) : null}
          </WaitGroupCard>
        </div>
      ) : (
        <div
          className={cn(
            'rounded-xl border border-dashed border-border-strong px-4 py-6 text-sm leading-relaxed text-muted',
            handoverClass,
          )}
        >
          {isTrulyEmpty
            ? t('waits.emptyAll')
            : t((!hasActiveFilter && EMPTY_GROUP[group]) || 'harness.noTaskMatches')}
        </div>
      )}

      {/* Bottom group: Run history + Background task banner switch */}
      <WaitGroupCard>
        <WaitValueRow label={t('waits.runsRow')} to={runsTo} onClick={onOpenRuns} />
        <div className="flex min-h-12 items-center gap-3 px-3.5 py-2.5">
          <span className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="text-sm text-foreground">{t('harness.bannerToggle.title')}</span>
            <span className="text-xs text-muted">
              {canManageBanner
                ? t('harness.bannerToggle.description')
                : t('harness.bannerToggle.readOnlyHint')}
            </span>
          </span>
          <Switch
            checked={bannerEnabled}
            onCheckedChange={onToggleBanner}
            disabled={bannerPending || !canManageBanner}
            label={t('harness.bannerToggle.title')}
            size="md"
          />
        </div>
      </WaitGroupCard>
    </div>
  );

  return (
    <div className="mx-auto w-full max-w-[1180px] py-1">
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,1fr)_440px]">
        <div className={cn('min-w-0', hasDetail && 'max-lg:hidden')}>{listColumn}</div>

        {hasDetail ? (
          <div className="min-w-0 self-start lg:rounded-xl lg:border lg:border-edge lg:bg-surface lg:p-5 lg:shadow-elevation-0">
            {detail}
          </div>
        ) : null}
      </div>
    </div>
  );
}
