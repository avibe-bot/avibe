import type { ReactNode } from 'react';
import { Filter, Plus, X } from 'lucide-react';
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
import { WaitGroupCard, WaitRowItem, WaitValueRow } from './WaitsPrimitives';

export interface WaitsPageViewProps {
  rows: readonly WaitRowViewModel[];
  counts: HarnessWaitCounts;
  group: HarnessWaitGroup;
  onGroupChange: (group: HarnessWaitGroup) => void;
  search: string;
  onSearchChange: (value: string) => void;
  /** Active owner/session scope label when ?owner= or ?session= is set. */
  ownerFilterLabel?: string | null;
  onClearOwnerFilter?: () => void;
  /** True only before the first server answer arrives (shows skeleton, never "0" or empty). */
  initialLoading?: boolean;
  /** Error message while keeping previously loaded rows visible. */
  error?: string | null;
  onRetry?: () => void;
  /** Pagination. */
  page: number;
  hasMore: boolean;
  onPageChange: (page: number) => void;
  /** Selected row key (`task:<id>` or `watch:<id>`). */
  selectedKey?: string | null;
  onSelect: (kind: 'task' | 'watch', id: string) => void;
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

export function WaitsPageView({
  rows,
  counts,
  group,
  onGroupChange,
  search,
  onSearchChange,
  ownerFilterLabel = null,
  onClearOwnerFilter,
  initialLoading = false,
  error = null,
  onRetry,
  page,
  hasMore,
  onPageChange,
  selectedKey = null,
  onSelect,
  detail = null,
  onOpenCreate,
  runsTo = '/harness?tab=runs',
  onOpenRuns,
  bannerEnabled,
  bannerPending = false,
  canManageBanner,
  onToggleBanner,
  onListPointerEnter,
  onListPointerLeave,
  onListPointerDown,
  onListPointerUp,
}: WaitsPageViewProps) {
  const { t } = useTranslation();
  const hasDetail = Boolean(detail);
  const handoverClass = useSkeletonHandover(initialLoading);
  const totalAcrossGroups = counts.waiting + counts.problem + counts.paused + counts.finished;
  const hasActiveFilter = Boolean(search.trim() || ownerFilterLabel);
  const isTrulyEmpty = !initialLoading && rows.length === 0 && totalAcrossGroups === 0 && !hasActiveFilter;

  const listColumn = (
    <div className="flex min-w-0 flex-col gap-4">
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
          className="flex gap-1 self-start rounded-lg border border-edge bg-surface p-1 shadow-elevation-0"
        >
          {WAIT_GROUPS.map((item) => {
            const active = group === item;
            const problemEmpty = item === 'problem' && !initialLoading && counts.problem === 0 && !active;
            return (
              <button
                key={item}
                type="button"
                role="tab"
                aria-selected={active}
                disabled={problemEmpty}
                onClick={() => onGroupChange(item)}
                className={cn(
                  'rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  active
                    ? 'bg-mint-soft text-mint-ink'
                    : problemEmpty
                      ? 'cursor-default text-muted/45'
                      : 'text-muted hover:text-foreground',
                )}
              >
                {waitGroupLabel(item, t)}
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

      {/* Inline error (keeps previous rows visible) */}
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

      {/* Rows / Skeleton / Empty */}
      {initialLoading ? (
        <WaitsListSkeleton />
      ) : rows.length > 0 ? (
        <div
          className={cn('flex flex-col gap-2', handoverClass)}
          onPointerEnter={onListPointerEnter}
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
                selected={selectedKey === row.key}
                onSelect={onSelect}
              />
            ))}
          </WaitGroupCard>

          {(page > 1 || hasMore) ? (
            <div className="flex items-center justify-end gap-2 px-1 pt-1">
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
              <span className="font-mono text-[10px] text-muted">
                {t('harness.pageLabel', { page })}
              </span>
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
          ) : null}
        </div>
      ) : (
        <div
          className={cn(
            'rounded-xl border border-dashed border-border-strong px-4 py-6 text-sm leading-relaxed text-muted',
            handoverClass,
          )}
        >
          {isTrulyEmpty ? t('waits.emptyAll') : t('harness.noTaskMatches')}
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
      <div
        className={cn(
          'grid gap-6',
          hasDetail ? 'grid-cols-1 lg:grid-cols-[minmax(0,1fr)_440px]' : 'grid-cols-1 lg:max-w-[720px]',
        )}
      >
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
