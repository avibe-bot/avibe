// Implements ui/design: settings/storage-slimming/*
// Settings · Diagnostics · Local database storage maintenance & one-click slimming.
// Split into a pure props-only view (`StorageSlimmingCardView`) and a wired container
// (`StorageSlimmingCard`) so both design frames and unit tests render the exact shipped view.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Database,
  HardDrive,
  Info,
  LoaderCircle,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  X,
  Zap,
} from 'lucide-react';

import {
  ApiError,
  useApi,
  type StorageSlimBreakdownItem,
  type StorageSlimCompactJob,
  type StorageSlimOnlineJob,
  type StorageSlimStatusResponse,
} from '@/context/ApiContext';
import { SettingsPanel, SettingsRow } from '@/components/settings/SettingsPrimitives';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { KeptTail } from '@/components/ui/kept-tail';
import { useLatestRef } from '@/lib/useLatestRef';
import { cn } from '@/lib/utils';

import { formatAutoSlimTime, formatStorageBytes } from './storageSlimmingFormat';

const ONLINE_POLL_MS = 1500;
const COMPACT_RECONNECT_POLL_MS = 3000;
const COMPACT_RECONNECT_TIMEOUT_MS = 5 * 60 * 1000;
const PENDING_COMPACT_TTL_MS = 30 * 60 * 1000;
const PENDING_COMPACT_STORAGE_KEY = 'avibe:storage-slim:pending-compact-job';

export type StorageSlimBusyAction = 'online' | 'cancel' | 'compact' | 'rescan' | null;

export interface StorageSlimNotice {
  tone: 'success' | 'warning' | 'info' | 'error';
  title: string;
  detail?: string;
}

export interface StorageSlimmingCardViewProps {
  status: StorageSlimStatusResponse;
  confirmOpen?: boolean;
  busyAction?: StorageSlimBusyAction;
  notice?: StorageSlimNotice | null;
  compactTimedOut?: boolean;
  /** Optional clock override for deterministic date formatting in frames/tests. */
  now?: Date;
  onOpenConfirm?: () => void;
  onCloseConfirm?: () => void;
  onConfirmCompact?: () => void;
  onStartOnline?: () => void;
  onCancelOnline?: () => void;
  onRescan?: () => void;
  onDismissNotice?: () => void;
  onRetryReconnect?: () => void;
  onDismissReconnectTimeout?: () => void;
}

interface PendingCompactRecord {
  jobId: string | null;
  startedAt: number;
}

function readPendingCompactRecord(nowMs: number = Date.now()): PendingCompactRecord | null {
  try {
    const raw = window.sessionStorage.getItem(PENDING_COMPACT_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PendingCompactRecord> | null;
    if (
      !parsed ||
      typeof parsed !== 'object' ||
      typeof parsed.startedAt !== 'number' ||
      !Number.isFinite(parsed.startedAt) ||
      nowMs - parsed.startedAt > PENDING_COMPACT_TTL_MS
    ) {
      window.sessionStorage.removeItem(PENDING_COMPACT_STORAGE_KEY);
      return null;
    }
    return {
      jobId: typeof parsed.jobId === 'string' ? parsed.jobId : null,
      startedAt: parsed.startedAt,
    };
  } catch {
    try {
      window.sessionStorage.removeItem(PENDING_COMPACT_STORAGE_KEY);
    } catch {
      // Ignore storage access errors in restricted browser contexts.
    }
    return null;
  }
}

function writePendingCompactRecord(record: PendingCompactRecord | null): void {
  try {
    if (record) {
      window.sessionStorage.setItem(PENDING_COMPACT_STORAGE_KEY, JSON.stringify(record));
    } else {
      window.sessionStorage.removeItem(PENDING_COMPACT_STORAGE_KEY);
    }
  } catch {
    // Ignore storage access errors in restricted browser contexts.
  }
}

const FALLBACK_COMPACTING_STATUS: StorageSlimStatusResponse = {
  ok: true,
  state: 'compacting',
  db_bytes: 0,
  wal_bytes: 0,
  freelist_bytes: 0,
  auto_vacuum: 'NONE',
  reclaimable_bytes: 0,
  estimated_after_bytes: 0,
  active_percent: 100,
  disk_free_bytes: null,
  disk_required_bytes: 0,
  disk_sufficient: true,
  disk_shortfall_bytes: 0,
  running_agents_count: 0,
  breakdown: [],
  online_job: {
    status: 'idle',
    job_id: null,
    stage: null,
    batches_done: 0,
    batches_total: 0,
    percent: 0,
    freed_bytes: 0,
    started_at: null,
    finished_at: null,
    error: null,
  },
  compact_job: {
    status: 'running',
    job_id: null,
    stage: 'running',
    before_bytes: null,
    after_bytes: null,
    freed_bytes: null,
    auto_vacuum_after: null,
    duration_seconds: null,
    finished_at: null,
    error: null,
  },
  auto_slim: {
    enabled: false,
    last_run_at: null,
    last_freed_bytes: null,
    last_status: null,
  },
  scanned_at: null,
};

const MetricCell: React.FC<{
  label: string;
  value: React.ReactNode;
  sublabel: React.ReactNode;
  valueClassName?: string;
}> = ({ label, value, sublabel, valueClassName }) => (
  <div className="flex min-w-0 flex-col gap-1 rounded-lg border border-edge bg-field px-3.5 py-3">
    <span className="text-xs font-medium text-muted">{label}</span>
    <span
      className={cn(
        'font-mono text-lg font-bold leading-tight tracking-tight tabular-nums text-foreground',
        valueClassName,
      )}
    >
      {value}
    </span>
    <span className="text-xs leading-snug text-muted">{sublabel}</span>
  </div>
);

function resolveBreakdownCopy(
  item: StorageSlimBreakdownItem,
  t: ReturnType<typeof useTranslation>['t'],
): { label: string; detail: string } {
  switch (item.id) {
    case 'thinking_signatures':
      return {
        label: t('settings.storageSlim.breakdown.items.thinking_signatures.label'),
        detail: t('settings.storageSlim.breakdown.items.thinking_signatures.detail'),
      };
    case 'compact_backfill':
      return {
        label: t('settings.storageSlim.breakdown.items.compact_backfill.label'),
        detail: t('settings.storageSlim.breakdown.items.compact_backfill.detail'),
      };
    case 'legacy_indexes':
      return {
        label: item.count > 0
          ? t('settings.storageSlim.breakdown.items.legacy_indexes.label', { count: item.count })
          : t('settings.storageSlim.breakdown.items.legacy_indexes.labelPlain'),
        detail: t('settings.storageSlim.breakdown.items.legacy_indexes.detail'),
      };
    case 'freelist_pages':
      return {
        label: t('settings.storageSlim.breakdown.items.freelist_pages.label'),
        detail: t('settings.storageSlim.breakdown.items.freelist_pages.detail'),
      };
    default:
      return {
        label: t('settings.storageSlim.breakdown.items.fallback.label'),
        detail: t('settings.storageSlim.breakdown.items.fallback.detail'),
      };
  }
}

function resolveOnlineStageCopy(
  stage: StorageSlimOnlineJob['stage'],
  t: ReturnType<typeof useTranslation>['t'],
): string {
  switch (stage) {
    case 'initializing':
      return t('settings.storageSlim.online.stages.initializing');
    case 'thinking_signatures':
      return t('settings.storageSlim.online.stages.thinking_signatures');
    case 'cache_baselines':
      return t('settings.storageSlim.online.stages.cache_baselines');
    case 'skill_catalogs':
      return t('settings.storageSlim.online.stages.skill_catalogs');
    case 'vault_audit_snapshots':
    case 'vault_audit':
      return t('settings.storageSlim.online.stages.vault_audit');
    case 'incremental_vacuum':
      return t('settings.storageSlim.online.stages.incremental_vacuum');
    case 'completed':
    case 'done':
      return t('settings.storageSlim.online.stages.done');
    default:
      return t('settings.storageSlim.online.stages.default');
  }
}

function resolveCompactStageCopy(
  stage: StorageSlimCompactJob['stage'],
  isLegacy: boolean,
  t: ReturnType<typeof useTranslation>['t'],
): string {
  switch (stage) {
    case 'scheduled':
    case 'stopping':
      return t('settings.storageSlim.compacting.stages.stopping');
    case 'running':
    case 'compacting':
      return isLegacy
        ? t('settings.storageSlim.compacting.stages.compacting')
        : t('settings.storageSlim.compacting.stages.compactingIncremental');
    case 'restarting':
      return t('settings.storageSlim.compacting.stages.restarting');
    default:
      return t('settings.storageSlim.compacting.stages.default');
  }
}

function isTerminalOnlineStatus(status: StorageSlimOnlineJob['status']): boolean {
  return status === 'completed' || status === 'cancelled' || status === 'failed';
}

export const StorageSlimmingCardView: React.FC<StorageSlimmingCardViewProps> = ({
  status,
  confirmOpen = false,
  busyAction = null,
  notice = null,
  compactTimedOut = false,
  now,
  onOpenConfirm,
  onCloseConfirm,
  onConfirmCompact,
  onStartOnline,
  onCancelOnline,
  onRescan,
  onDismissNotice,
  onRetryReconnect,
  onDismissReconnectTimeout,
}) => {
  const { t, i18n } = useTranslation();
  const { state } = status;
  const isLegacy = status.auto_vacuum === 'NONE';
  const dbSizeLabel = formatStorageBytes(status.db_bytes);
  const hasReclaimable = status.reclaimable_bytes > 0;
  const reclaimableLabel = formatStorageBytes(status.reclaimable_bytes);
  const estimatedAfterLabel = formatStorageBytes(status.estimated_after_bytes);
  const diskFreeKnown = status.disk_free_bytes != null && Number.isFinite(status.disk_free_bytes);
  const diskFreeLabel = diskFreeKnown
    ? formatStorageBytes(status.disk_free_bytes)
    : t('settings.storageSlim.metrics.diskUnknown');
  const diskRequiredLabel = formatStorageBytes(status.disk_required_bytes);
  const diskShortfallLabel =
    diskFreeKnown && status.disk_shortfall_bytes > 0
      ? formatStorageBytes(status.disk_shortfall_bytes)
      : null;
  const clampedActive = hasReclaimable
    ? Math.max(8, Math.min(96, Math.round(status.active_percent)))
    : 100;
  const visibleBreakdown = status.breakdown.filter((item) => item.bytes > 0 || item.count > 0);
  const showBreakdown =
    (state === 'reclaimable' || state === 'low-disk-blocked') && visibleBreakdown.length > 0;
  const onlineJob = status.online_job;
  const onlinePercent = Math.max(0, Math.min(100, Math.round(onlineJob.percent)));
  const isCancellingOnline = busyAction === 'cancel' || onlineJob.status === 'cancelling';
  const isStartingOnline = busyAction === 'online';
  const isStartingCompact = busyAction === 'compact';
  const isRescanning = busyAction === 'rescan';

  const lastAutoRunMeta = (() => {
    const parsedTime = formatAutoSlimTime(status.auto_slim.last_run_at, i18n.language, now);
    if (!parsedTime) return undefined;
    const formattedTime =
      parsedTime.kind === 'today'
        ? t('settings.storageSlim.healthy.autoLastRunToday', { time: parsedTime.time })
        : parsedTime.value;
    if (status.auto_slim.last_freed_bytes && status.auto_slim.last_freed_bytes > 0) {
      return t('settings.storageSlim.healthy.autoLastRunFreed', {
        time: formattedTime,
        size: formatStorageBytes(status.auto_slim.last_freed_bytes),
      });
    }
    return t('settings.storageSlim.healthy.autoLastRunClean', { time: formattedTime });
  })();

  const statusBadge = (() => {
    if (state === 'healthy') {
      return (
        <Badge variant="success">
          <CheckCircle2 className="size-3" />
          {t('settings.storageSlim.badgeHealthy')}
        </Badge>
      );
    }
    if (state === 'compacting') {
      if (compactTimedOut) {
        return (
          <Badge variant="warning">
            <AlertTriangle className="size-3" />
            {t('settings.storageSlim.compacting.timeoutTitle')}
          </Badge>
        );
      }
      return (
        <Badge variant="info">
          <LoaderCircle className="size-3 motion-safe:animate-spin" />
          {t('settings.storageSlim.badgeCompacting')}
        </Badge>
      );
    }
    if (state === 'running-online') {
      return (
        <Badge variant="info">
          <LoaderCircle className="size-3 motion-safe:animate-spin" />
          {t('settings.storageSlim.badgeRunningOnline')}
        </Badge>
      );
    }
    if (state === 'low-disk-blocked') {
      return (
        <Badge variant="warning">
          <AlertTriangle className="size-3" />
          {t('settings.storageSlim.badgeLowDisk')}
        </Badge>
      );
    }
    return (
      <Badge variant="warning">
        {hasReclaimable
          ? t('settings.storageSlim.badgeReclaimable', { size: reclaimableLabel })
          : t('settings.storageSlim.badgeReclaimableGeneric')}
      </Badge>
    );
  })();

  const panelDescription = (() => {
    if (state === 'healthy') return t('settings.storageSlim.descriptionHealthy');
    if (state === 'compacting') {
      return isLegacy
        ? t('settings.storageSlim.descriptionCompacting')
        : t('settings.storageSlim.descriptionCompactingIncremental');
    }
    if (state === 'running-online') return t('settings.storageSlim.descriptionRunningOnline');
    return isLegacy
      ? t('settings.storageSlim.descriptionLegacy')
      : t('settings.storageSlim.descriptionIncrementalReclaimable');
  })();

  const compactActionNote = (() => {
    if (isLegacy && hasReclaimable) {
      return t('settings.storageSlim.actions.compactNoteBody', { size: reclaimableLabel });
    }
    if (isLegacy) {
      return t('settings.storageSlim.actions.compactNoteBodyLegacyNoReclaimable');
    }
    if (hasReclaimable) {
      return t('settings.storageSlim.actions.compactNoteBodyIncremental', { size: reclaimableLabel });
    }
    return t('settings.storageSlim.actions.compactNoteBodyIncrementalNoReclaimable');
  })();

  const confirmDescription = (() => {
    if (isLegacy && hasReclaimable) {
      return t('settings.storageSlim.confirm.description', { size: reclaimableLabel });
    }
    if (isLegacy) {
      return t('settings.storageSlim.confirm.descriptionLegacyNoReclaimable');
    }
    if (hasReclaimable) {
      return t('settings.storageSlim.confirm.descriptionIncremental', { size: reclaimableLabel });
    }
    return t('settings.storageSlim.confirm.descriptionIncrementalNoReclaimable');
  })();

  const diskSublabel = (() => {
    if (!diskFreeKnown) return t('settings.storageSlim.metrics.diskUnknownSub');
    if (state === 'low-disk-blocked') {
      return diskShortfallLabel
        ? t('settings.storageSlim.metrics.diskShort', {
            required: diskRequiredLabel,
            shortfall: diskShortfallLabel,
          })
        : t('settings.storageSlim.metrics.diskInsufficient', { required: diskRequiredLabel });
    }
    if (state === 'healthy') return t('settings.storageSlim.metrics.diskHealthy');
    return t('settings.storageSlim.metrics.diskReady', { required: diskRequiredLabel });
  })();

  return (
    <>
      <SettingsPanel
        descriptionFullWidth
        title={
          <span className="inline-flex items-center gap-2">
            <Database className="size-3.5 text-mint-ink" />
            {t('settings.storageSlim.title')}
          </span>
        }
        description={panelDescription}
        actions={statusBadge}
      >
        {/* Dismissible post-action / conflict notice */}
        {notice && (
          <div className="border-b border-border px-5 py-3">
            <div
              role={notice.tone === 'error' || notice.tone === 'warning' ? 'alert' : 'status'}
              className={clsx(
                'flex items-start gap-2.5 rounded-lg border px-3.5 py-2.5 text-xs leading-relaxed',
                notice.tone === 'success' && 'border-mint/35 bg-mint-soft text-foreground',
                notice.tone === 'warning' && 'border-gold/40 bg-gold/10 text-foreground',
                notice.tone === 'info' && 'border-cyan/40 bg-cyan-soft text-foreground',
                notice.tone === 'error' && 'border-destructive/40 bg-destructive/10 text-foreground',
              )}
            >
              {notice.tone === 'success' && (
                <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-mint-ink" />
              )}
              {notice.tone === 'warning' && (
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
              )}
              {notice.tone === 'info' && (
                <Info className="mt-0.5 size-4 shrink-0 text-cyan-ink" />
              )}
              {notice.tone === 'error' && (
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-destructive-ink" />
              )}
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="font-semibold text-foreground">{notice.title}</span>
                {notice.detail && <span className="text-xs text-muted">{notice.detail}</span>}
              </div>
              {onDismissNotice && (
                <button
                  type="button"
                  onClick={onDismissNotice}
                  aria-label={t('settings.storageSlim.notices.dismiss')}
                  className="rounded-md p-0.5 text-muted transition hover:bg-wash hover:text-foreground"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
          </div>
        )}

        {/* Top metrics strip (omitted only when reconnecting with unknown pre-restart snapshot) */}
        {!(state === 'compacting' && status.db_bytes <= 0) && (
          <div className="flex flex-col gap-3.5 border-b border-border px-5 py-4">
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
              <MetricCell
                label={t('settings.storageSlim.metrics.dbSize')}
                value={dbSizeLabel}
                sublabel={
                  <span className="inline-flex items-center gap-1.5 font-mono text-2xs">
                    <span>{t('settings.storageSlim.metrics.autoVacuumLabel')}</span>
                    <span className={clsx('font-semibold', isLegacy ? 'text-gold-ink' : 'text-mint-ink')}>
                      {status.auto_vacuum}
                    </span>
                  </span>
                }
              />

              {state === 'running-online' ? (
                <MetricCell
                  label={t('settings.storageSlim.metrics.freedInternally')}
                  value={formatStorageBytes(onlineJob.freed_bytes)}
                  valueClassName="text-cyan-ink"
                  sublabel={
                    onlineJob.batches_total > 0
                      ? t('settings.storageSlim.metrics.batchesDone', {
                          done: onlineJob.batches_done,
                          total: onlineJob.batches_total,
                        })
                      : t('settings.storageSlim.metrics.batchesInProgress')
                  }
                />
              ) : state === 'healthy' ? (
                <MetricCell
                  label={t('settings.storageSlim.metrics.reclaimable')}
                  value="0 MB"
                  valueClassName="text-mint-ink"
                  sublabel={t('settings.storageSlim.metrics.noDeadWeight')}
                />
              ) : (
                <MetricCell
                  label={t('settings.storageSlim.metrics.reclaimable')}
                  value={hasReclaimable ? t('settings.storageSlim.metrics.approxSize', { size: reclaimableLabel }) : '0 MB'}
                  valueClassName={hasReclaimable ? 'text-gold-ink' : 'text-mint-ink'}
                  sublabel={
                    hasReclaimable && status.estimated_after_bytes > 0
                      ? t('settings.storageSlim.metrics.estimatedAfter', { size: estimatedAfterLabel })
                      : hasReclaimable
                        ? t('settings.storageSlim.metrics.safeToReclaim')
                        : t('settings.storageSlim.metrics.noDeadWeight')
                  }
                />
              )}

              <MetricCell
                label={t('settings.storageSlim.metrics.diskFree')}
                value={diskFreeLabel}
                valueClassName={state === 'low-disk-blocked' ? 'text-destructive-ink' : undefined}
                sublabel={diskSublabel}
              />
            </div>

            {/* Storage composition bar shown only when reclaimable space > 0 */}
            {(state === 'reclaimable' || state === 'low-disk-blocked') && hasReclaimable && (
              <div className="flex flex-col gap-1.5">
                <div
                  className="flex h-2 w-full overflow-hidden rounded-full bg-field"
                  role="img"
                  aria-label={t('settings.storageSlim.composition.ariaLabel')}
                >
                  <div className="h-full bg-mint" style={{ width: `${clampedActive}%` }} />
                  <div className="h-full bg-gold" style={{ width: `${100 - clampedActive}%` }} />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-xs text-muted">
                  <span className="inline-flex items-center gap-1.5">
                    <span className="size-2 rounded-full bg-mint" />
                    {t('settings.storageSlim.composition.activeData', { size: estimatedAfterLabel })}
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="size-2 rounded-full bg-gold" />
                    {t('settings.storageSlim.composition.reclaimableData', { size: reclaimableLabel })}
                  </span>
                </div>
              </div>
            )}
          </div>
        )}

        {/* Reclaimable breakdown */}
        {showBreakdown && (
          <div className="flex flex-col border-b border-border">
            <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-0.5 border-b border-border/60 bg-surface-2/40 px-5 py-2.5">
              <h3 className="font-mono text-2xs font-bold uppercase tracking-widest text-muted">
                {t('settings.storageSlim.breakdown.heading')}
              </h3>
              <span className="text-xs text-muted">
                {t('settings.storageSlim.breakdown.safetyShort')}
              </span>
            </div>
            <div className="flex flex-col divide-y divide-border">
              {visibleBreakdown.map((item) => {
                const copy = resolveBreakdownCopy(item, t);
                return (
                  <div
                    key={item.id}
                    className="flex items-start justify-between gap-4 px-5 py-2.5"
                  >
                    <div className="flex min-w-0 flex-col gap-0.5">
                      <span className="text-sm font-medium text-foreground">{copy.label}</span>
                      <span className="text-xs leading-relaxed text-muted">{copy.detail}</span>
                    </div>
                    <span className="shrink-0 pt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
                      {t('settings.storageSlim.metrics.approxSize', { size: formatStorageBytes(item.bytes) })}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {/* Active online slimming progress */}
        {state === 'running-online' && (
          <div className="flex flex-col gap-3 border-b border-border px-5 py-4">
            <div className="flex items-center justify-between gap-4">
              <div className="flex min-w-0 items-center gap-2 text-sm font-medium text-foreground">
                <LoaderCircle className="size-3.5 shrink-0 text-cyan-ink motion-safe:animate-spin" />
                <span className="truncate">{resolveOnlineStageCopy(onlineJob.stage, t)}</span>
              </div>
              <span className="shrink-0 font-mono text-xs font-bold tabular-nums text-cyan-ink">
                {t('settings.storageSlim.online.percent', { percent: onlinePercent })}
              </span>
            </div>
            <div
              className="h-2 w-full overflow-hidden rounded-full bg-field"
              role="progressbar"
              aria-label={t('settings.storageSlim.online.progressLabel')}
              aria-valuenow={onlinePercent}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              <div
                className="h-full rounded-full bg-cyan transition-all"
                style={{ width: `${onlinePercent}%` }}
              />
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-mint shadow-glow-dot-mint" />
                {t('settings.storageSlim.online.serviceRunning')}
              </span>
              {onlineJob.batches_total > 0 && (
                <span className="font-mono text-2xs">
                  {t('settings.storageSlim.online.batchCounter', {
                    done: onlineJob.batches_done,
                    total: onlineJob.batches_total,
                  })}
                </span>
              )}
            </div>
          </div>
        )}

        {/* Active offline compaction + auto-restart progress or timeout escape hatch */}
        {state === 'compacting' && (
          compactTimedOut ? (
            <div className="flex flex-col gap-3 px-5 py-4">
              <div
                role="alert"
                className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-xs leading-relaxed"
              >
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <div className="flex min-w-0 flex-col gap-0.5">
                  <span className="font-semibold text-foreground">
                    {t('settings.storageSlim.compacting.timeoutTitle')}
                  </span>
                  <span className="text-xs text-muted">
                    {t('settings.storageSlim.compacting.timeoutDetail')}
                  </span>
                </div>
              </div>
              <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
                <Button
                  type="button"
                  variant="brand"
                  size="xs"
                  className="w-full sm:w-auto"
                  onClick={onRetryReconnect}
                >
                  <RefreshCw className="size-3.5" />
                  {t('settings.storageSlim.compacting.retryButton')}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  className="w-full sm:w-auto"
                  onClick={onDismissReconnectTimeout}
                >
                  {t('settings.storageSlim.compacting.dismissButton')}
                </Button>
              </div>
            </div>
          ) : (
            <div className="flex flex-col gap-3 px-5 py-4" role="status" aria-live="polite">
              <div className="flex items-center gap-2 text-sm font-medium text-foreground">
                <LoaderCircle className="size-4 shrink-0 text-cyan-ink motion-safe:animate-spin" />
                <span>{resolveCompactStageCopy(status.compact_job.stage, isLegacy, t)}</span>
              </div>
              <div className="h-2 w-full overflow-hidden rounded-full bg-field" aria-hidden="true">
                <div className="h-full w-2/3 rounded-full bg-cyan/80 motion-safe:animate-pulse" />
              </div>
              <div className="flex flex-col gap-1 text-xs leading-relaxed text-muted">
                <p>{t('settings.storageSlim.compacting.reassurance')}</p>
                <p className="inline-flex items-center gap-1.5 text-cyan-ink">
                  <LoaderCircle className="size-3 shrink-0 motion-safe:animate-spin" />
                  {t('settings.storageSlim.compacting.waitingReconnect')}
                </p>
              </div>
            </div>
          )
        )}

        {/* Healthy state maintenance rows */}
        {state === 'healthy' && (
          <>
            <SettingsRow
              tone="success"
              title={t('settings.storageSlim.healthy.autoTitle')}
              description={t('settings.storageSlim.healthy.autoDescription')}
              meta={lastAutoRunMeta}
              control={
                <Badge variant={status.auto_slim.enabled ? 'success' : 'secondary'}>
                  {status.auto_slim.enabled && <Check className="size-3" />}
                  {status.auto_slim.enabled
                    ? t('settings.storageSlim.healthy.autoEnabled')
                    : t('settings.storageSlim.healthy.autoDisabled')}
                </Badge>
              }
            />
            <SettingsRow
              title={t('settings.storageSlim.healthy.manualTitle')}
              description={t('settings.storageSlim.healthy.manualDescription')}
              control={
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  disabled={isRescanning}
                  onClick={onRescan}
                >
                  <RefreshCw className={clsx('size-3.5', isRescanning && 'motion-safe:animate-spin')} />
                  {isRescanning
                    ? t('settings.storageSlim.healthy.rescanningButton')
                    : t('settings.storageSlim.healthy.rescanButton')}
                </Button>
              }
            />
          </>
        )}

        {/* Action footer for reclaimable */}
        {state === 'reclaimable' && (
          <div className="flex flex-col gap-3 px-5 py-4">
            <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
              <Button
                type="button"
                variant="brand"
                size="sm"
                className="w-full sm:w-auto"
                disabled={isStartingOnline || isStartingCompact}
                onClick={onOpenConfirm}
              >
                <Sparkles className="size-3.5" />
                {t('settings.storageSlim.actions.compact')}
              </Button>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="w-full sm:w-auto"
                disabled={isStartingOnline || isStartingCompact}
                onClick={onStartOnline}
              >
                {isStartingOnline ? (
                  <LoaderCircle className="size-3.5 motion-safe:animate-spin" />
                ) : (
                  <Zap className="size-3.5" />
                )}
                {isStartingOnline
                  ? t('settings.storageSlim.actions.starting')
                  : t('settings.storageSlim.actions.slimOnline')}
              </Button>
            </div>
            <div className="flex flex-col gap-1 text-xs leading-relaxed text-muted">
              <p>
                <span className="font-medium text-foreground">
                  {t('settings.storageSlim.actions.compactNoteLead')}
                </span>
                {compactActionNote}
              </p>
              <p>
                <span className="font-medium text-foreground">
                  {t('settings.storageSlim.actions.slimOnlineNoteLead')}
                </span>
                {t('settings.storageSlim.actions.slimOnlineNoteBody')}
              </p>
            </div>
          </div>
        )}

        {/* Action footer for low-disk-blocked */}
        {state === 'low-disk-blocked' && (
          <div className="flex flex-col gap-3 px-5 py-4">
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-xs leading-relaxed"
            >
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
              <div className="flex min-w-0 flex-col gap-0.5">
                <span className="font-semibold text-foreground">
                  {diskFreeKnown
                    ? t('settings.storageSlim.lowDisk.title', { required: diskRequiredLabel })
                    : t('settings.storageSlim.lowDisk.titleUnknown', { required: diskRequiredLabel })}
                </span>
                <span className="text-xs text-muted">
                  {diskFreeKnown
                    ? t('settings.storageSlim.lowDisk.detail', { free: diskFreeLabel })
                    : t('settings.storageSlim.lowDisk.detailUnknown')}
                </span>
              </div>
            </div>

            <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
              <Button
                type="button"
                variant="brand"
                size="sm"
                className="w-full sm:w-auto"
                disabled={isStartingOnline}
                onClick={onStartOnline}
              >
                {isStartingOnline ? (
                  <LoaderCircle className="size-3.5 motion-safe:animate-spin" />
                ) : (
                  <Zap className="size-3.5" />
                )}
                {isStartingOnline
                  ? t('settings.storageSlim.actions.starting')
                  : t('settings.storageSlim.actions.slimOnlineFallback')}
              </Button>
              <Button type="button" variant="secondary" size="sm" disabled className="w-full sm:w-auto">
                <HardDrive className="size-3.5" />
                {t('settings.storageSlim.actions.compact')}
              </Button>
            </div>
          </div>
        )}

        {/* Action footer for running-online */}
        {state === 'running-online' && (
          <div className="flex flex-col gap-3 px-5 py-3.5 sm:flex-row sm:items-center sm:justify-between">
            <p className="text-xs leading-relaxed text-muted">
              {t('settings.storageSlim.online.cancelHint')}
            </p>
            <Button
              type="button"
              variant="secondary"
              size="xs"
              className="w-full shrink-0 sm:w-auto"
              disabled={isCancellingOnline}
              onClick={onCancelOnline}
            >
              {isCancellingOnline && <LoaderCircle className="size-3.5 motion-safe:animate-spin" />}
              {isCancellingOnline
                ? t('settings.storageSlim.online.cancellingButton')
                : t('settings.storageSlim.online.cancelButton')}
            </Button>
          </div>
        )}
      </SettingsPanel>

      {/* Confirmation dialog kept mounted so Radix restores focus cleanly on close */}
      <Dialog
        open={confirmOpen}
        onOpenChange={(open) => {
          if (!open && !isStartingCompact) onCloseConfirm?.();
        }}
      >
        <DialogContent
          className="max-w-lg content-start"
          keepOnOutsideClick={isStartingCompact}
          closeLabel={t('common.close')}
        >
          <DialogHeader>
            <DialogTitle className="text-balance">
              {t('settings.storageSlim.confirm.title')}
            </DialogTitle>
            <DialogDescription>
              <KeptTail text={confirmDescription} />
            </DialogDescription>
          </DialogHeader>

          {/* Safety guarantee callout */}
          <div className="flex items-start gap-2.5 rounded-lg border border-mint/35 bg-mint-soft px-3.5 py-3">
            <ShieldCheck className="mt-0.5 size-4 shrink-0 text-mint-ink" />
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="text-sm font-semibold text-foreground">
                {t('settings.storageSlim.confirm.safetyTitle')}
              </span>
              <span className="text-xs leading-relaxed text-muted">
                {t('settings.storageSlim.confirm.safetyDetail')}
              </span>
            </div>
          </div>

          {/* Live preflight checks */}
          <div className="flex flex-col divide-y divide-border overflow-hidden rounded-lg border border-border bg-field/60">
            <div className="flex items-start gap-3 px-3.5 py-2.5">
              <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-mint-ink" />
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-sm font-medium text-foreground">
                    {t('settings.storageSlim.confirm.diskCheckTitle')}
                  </span>
                  <div className="flex items-center gap-1.5">
                    <span className="font-mono text-xs text-muted tabular-nums">
                      {t('settings.storageSlim.confirm.diskCheckRatio', {
                        free: diskFreeLabel,
                        required: diskRequiredLabel,
                      })}
                    </span>
                    <Badge variant="success" className="px-2 py-0 text-2xs">
                      {t('settings.storageSlim.confirm.diskCheckPass')}
                    </Badge>
                  </div>
                </div>
                <span className="text-xs leading-relaxed text-muted">
                  {t('settings.storageSlim.confirm.diskCheckDetail')}
                </span>
              </div>
            </div>

            <div className="flex items-start gap-3 px-3.5 py-2.5">
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-sm font-medium text-foreground">
                    {t('settings.storageSlim.confirm.restartTitle')}
                  </span>
                  <Badge variant="warning" className="px-2 py-0 text-2xs">
                    {t('settings.storageSlim.confirm.restartDuration')}
                  </Badge>
                </div>
                <span className="text-xs leading-relaxed text-muted">
                  {status.running_agents_count > 0
                    ? t('settings.storageSlim.confirm.restartDetailWithAgents', {
                        count: status.running_agents_count,
                      })
                    : t('settings.storageSlim.confirm.restartDetailNoAgents')}
                </span>
              </div>
            </div>

            {isLegacy && (
              <div className="flex items-start gap-3 px-3.5 py-2.5">
                <Sparkles className="mt-0.5 size-4 shrink-0 text-cyan-ink" />
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="text-sm font-medium text-foreground">
                    {t('settings.storageSlim.confirm.switchTitle')}
                  </span>
                  <span className="text-xs leading-relaxed text-muted">
                    {t('settings.storageSlim.confirm.switchDetail')}
                  </span>
                </div>
              </div>
            )}
          </div>

          <DialogFooter className="pt-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={isStartingCompact}
              onClick={onCloseConfirm}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="brand"
              size="sm"
              disabled={isStartingCompact}
              onClick={onConfirmCompact}
            >
              {isStartingCompact ? (
                <LoaderCircle className="size-3.5 motion-safe:animate-spin" />
              ) : (
                <Sparkles className="size-3.5" />
              )}
              {isStartingCompact
                ? t('settings.storageSlim.confirm.submitting')
                : t('settings.storageSlim.confirm.submit')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
};

export const StorageSlimmingCard: React.FC = () => {
  const { t } = useTranslation();
  const tRef = useLatestRef(t);
  const api = useApi();

  const [status, setStatus] = useState<StorageSlimStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busyAction, setBusyAction] = useState<StorageSlimBusyAction>(null);
  const [notice, setNotice] = useState<StorageSlimNotice | null>(null);
  const [reconnectingCompact, setReconnectingCompact] = useState(false);
  const [compactTimedOut, setCompactTimedOut] = useState(false);

  const aliveRef = useRef(true);
  const actionInFlightRef = useRef(false);
  const trackedOnlineJobRef = useRef<string | null>(null);
  const pendingCompactRef = useRef<PendingCompactRecord | null>(null);
  const reconnectStartedAtRef = useRef<number>(0);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const buildCompactResultNotice = useCallback(
    (job: StorageSlimCompactJob): StorageSlimNotice | null => {
      const translate = tRef.current;
      if (job.status === 'succeeded') {
        const hasShrink =
          job.freed_bytes != null &&
          job.freed_bytes > 0 &&
          job.before_bytes != null &&
          job.after_bytes != null &&
          job.before_bytes > job.after_bytes;
        const freed =
          job.freed_bytes != null && job.freed_bytes > 0
            ? formatStorageBytes(job.freed_bytes)
            : null;
        return {
          tone: 'success',
          title: freed
            ? translate('settings.storageSlim.notices.compactSucceededTitle', { freed })
            : translate('settings.storageSlim.notices.compactSucceededSimple'),
          detail: hasShrink
            ? translate('settings.storageSlim.notices.compactSucceededDetail', {
                before: formatStorageBytes(job.before_bytes),
                after: formatStorageBytes(job.after_bytes),
                mode: job.auto_vacuum_after ?? 'INCREMENTAL',
              })
            : undefined,
        };
      }
      if (job.status === 'failed') {
        return {
          tone: 'warning',
          title: translate('settings.storageSlim.notices.compactFailedTitle'),
          detail: job.error
            ? translate('settings.storageSlim.notices.compactFailedDetail', { error: job.error })
            : translate('settings.storageSlim.notices.compactFailedNoDetail'),
        };
      }
      return null;
    },
    [tRef],
  );

  const applyStatusUpdate = useCallback(
    (next: StorageSlimStatusResponse, opts?: { fromReconnect?: boolean; allowOnlineNotice?: boolean }) => {
      const translate = tRef.current;
      setStatus(next);

      const isOnlineActive =
        next.state === 'running-online' ||
        next.online_job.status === 'running' ||
        next.online_job.status === 'cancelling';

      if (isOnlineActive) {
        trackedOnlineJobRef.current = next.online_job.job_id ?? 'active';
      } else if (opts?.allowOnlineNotice && trackedOnlineJobRef.current) {
        trackedOnlineJobRef.current = null;
        const freed = formatStorageBytes(next.online_job.freed_bytes);
        if (next.online_job.status === 'completed') {
          setNotice({
            tone: 'success',
            title: translate('settings.storageSlim.notices.onlineCompleted', { freed }),
          });
        } else if (next.online_job.status === 'cancelled') {
          setNotice({
            tone: 'info',
            title: translate('settings.storageSlim.notices.onlineCancelled', { freed }),
          });
        } else if (next.online_job.status === 'failed') {
          setNotice({
            tone: 'warning',
            title: translate('settings.storageSlim.notices.onlineFailed', {
              error: next.online_job.error || translate('settings.storageSlim.notices.errorGeneric'),
            }),
          });
        }
      }

      const isCompactActive =
        next.state === 'compacting' ||
        next.compact_job.status === 'scheduled' ||
        next.compact_job.status === 'running';

      if (isCompactActive) {
        const record: PendingCompactRecord = {
          jobId: next.compact_job.job_id ?? pendingCompactRef.current?.jobId ?? null,
          startedAt: pendingCompactRef.current?.startedAt ?? Date.now(),
        };
        pendingCompactRef.current = record;
        writePendingCompactRecord(record);
        reconnectStartedAtRef.current = record.startedAt;
        setCompactTimedOut(false);
        setReconnectingCompact(true);
      } else if (opts?.fromReconnect || pendingCompactRef.current) {
        const pendingId = pendingCompactRef.current?.jobId ?? null;
        const matchesOrFinished =
          !pendingId ||
          !next.compact_job.job_id ||
          next.compact_job.job_id === pendingId;
        pendingCompactRef.current = null;
        writePendingCompactRecord(null);
        setCompactTimedOut(false);
        setReconnectingCompact(false);
        if (matchesOrFinished) {
          const resultNotice = buildCompactResultNotice(next.compact_job);
          if (resultNotice) setNotice(resultNotice);
        }
      }
    },
    [buildCompactResultNotice, tRef],
  );

  // Initial load on mount
  useEffect(() => {
    const restoredPending = readPendingCompactRecord();
    pendingCompactRef.current = restoredPending;
    if (restoredPending) {
      reconnectStartedAtRef.current = restoredPending.startedAt;
    }
    const controller = new AbortController();
    let cancelled = false;
    void api
      .getStorageSlimStatus({ signal: controller.signal })
      .then((res) => {
        if (cancelled || !aliveRef.current) return;
        applyStatusUpdate(res);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (cancelled || !aliveRef.current) return;
        if (err instanceof ApiError && (err.status === 403 || err.status === 404)) {
          pendingCompactRef.current = null;
          writePendingCompactRecord(null);
          setUnavailable(true);
          setLoading(false);
          return;
        }
        // If we reloaded mid-compaction restart, enter calm reconnect mode (respecting timeout).
        if (pendingCompactRef.current) {
          reconnectStartedAtRef.current = pendingCompactRef.current.startedAt;
          if (Date.now() - reconnectStartedAtRef.current >= COMPACT_RECONNECT_TIMEOUT_MS) {
            setCompactTimedOut(true);
          } else {
            setReconnectingCompact(true);
          }
          setLoading(false);
          return;
        }
        setUnavailable(true);
        setLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [api, applyStatusUpdate]);

  const isOnlinePolling =
    !unavailable &&
    !reconnectingCompact &&
    !compactTimedOut &&
    (status?.state === 'running-online' ||
      status?.online_job.status === 'running' ||
      status?.online_job.status === 'cancelling');

  // Online slimming poll loop (1.5s chained timeout, cleaned up on unmount/completion)
  useEffect(() => {
    if (!isOnlinePolling) return;
    let cancelled = false;
    let timerId: number | null = null;

    const tick = async () => {
      try {
        const next = await api.getStorageSlimStatus({ unanswered: 'fail' });
        if (cancelled || !aliveRef.current) return;
        const stillRunning =
          next.state === 'running-online' ||
          next.online_job.status === 'running' ||
          next.online_job.status === 'cancelling';

        if (!stillRunning) {
          applyStatusUpdate(next, { allowOnlineNotice: true });
          // Stopping the poll effect flips `cancelled = true` on cleanup; keep the
          // post-completion rescan alive while mounted unless a newer job takes over.
          try {
            const refreshed = await api.getStorageSlimStatus({ refresh: true, unanswered: 'fail' });
            if (aliveRef.current && !trackedOnlineJobRef.current && !pendingCompactRef.current) {
              applyStatusUpdate(refreshed);
            }
          } catch {
            // Keep the latest known snapshot if the refresh read fails transiently.
          }
          return;
        }

        applyStatusUpdate(next);
      } catch {
        // Keep polling transiently while an online job is running.
      }
      if (!cancelled && aliveRef.current) {
        timerId = window.setTimeout(() => {
          void tick();
        }, ONLINE_POLL_MS);
      }
    };

    timerId = window.setTimeout(() => {
      void tick();
    }, ONLINE_POLL_MS);

    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
    };
  }, [api, applyStatusUpdate, isOnlinePolling]);

  const isCompactPolling =
    !unavailable && !compactTimedOut && (reconnectingCompact || status?.state === 'compacting');

  // Resilient auto-reconnect poll loop during offline compact + restart (3s chained timeout,
  // bounded by an independent 5-minute deadline timer that also aborts pending fetches).
  useEffect(() => {
    if (!isCompactPolling) return;
    let cancelled = false;
    let timerId: number | null = null;
    let deadlineTimerId: number | null = null;
    let activeController: AbortController | null = null;

    const triggerTimeout = () => {
      if (cancelled || !aliveRef.current) return;
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
      activeController?.abort();
      setReconnectingCompact(false);
      setCompactTimedOut(true);
    };

    const remainingMs = COMPACT_RECONNECT_TIMEOUT_MS - (Date.now() - reconnectStartedAtRef.current);
    if (remainingMs <= 0) {
      deadlineTimerId = window.setTimeout(triggerTimeout, 0);
      return () => {
        cancelled = true;
        if (deadlineTimerId !== null) window.clearTimeout(deadlineTimerId);
      };
    }

    deadlineTimerId = window.setTimeout(triggerTimeout, remainingMs);

    const tick = async () => {
      if (cancelled || !aliveRef.current) return;
      const controller = new AbortController();
      activeController = controller;
      try {
        const next = await api.getStorageSlimStatus({ refresh: true, signal: controller.signal, unanswered: 'fail' });
        if (cancelled || !aliveRef.current) return;
        const stillCompacting =
          next.state === 'compacting' ||
          next.compact_job.status === 'scheduled' ||
          next.compact_job.status === 'running';
        applyStatusUpdate(next, { fromReconnect: true });
        if (!stillCompacting) {
          if (deadlineTimerId !== null) window.clearTimeout(deadlineTimerId);
          return;
        }
      } catch (err: unknown) {
        if (cancelled || !aliveRef.current) return;
        if (err instanceof ApiError && (err.status === 403 || err.status === 404)) {
          if (deadlineTimerId !== null) window.clearTimeout(deadlineTimerId);
          pendingCompactRef.current = null;
          writePendingCompactRecord(null);
          setReconnectingCompact(false);
          setCompactTimedOut(false);
          setUnavailable(true);
          return;
        }
        // Other transient network / 502 / 503 errors are expected while Avibe restarts.
      } finally {
        if (activeController === controller) {
          activeController = null;
        }
      }

      if (!cancelled && aliveRef.current) {
        if (Date.now() - reconnectStartedAtRef.current >= COMPACT_RECONNECT_TIMEOUT_MS) {
          triggerTimeout();
          return;
        }
        timerId = window.setTimeout(() => {
          void tick();
        }, COMPACT_RECONNECT_POLL_MS);
      }
    };

    timerId = window.setTimeout(() => {
      void tick();
    }, COMPACT_RECONNECT_POLL_MS);

    return () => {
      cancelled = true;
      if (timerId !== null) window.clearTimeout(timerId);
      if (deadlineTimerId !== null) window.clearTimeout(deadlineTimerId);
      activeController?.abort();
    };
  }, [api, applyStatusUpdate, isCompactPolling]);

  const refreshStatusQuietly = useCallback(async () => {
    try {
      const refreshed = await api.getStorageSlimStatus({ refresh: true, unanswered: 'fail' });
      if (aliveRef.current) applyStatusUpdate(refreshed);
    } catch {
      // Best-effort refresh after conflict errors or terminal actions.
    }
  }, [api, applyStatusUpdate]);

  const handleStartOnline = useCallback(async () => {
    if (actionInFlightRef.current) return;
    actionInFlightRef.current = true;
    setBusyAction('online');
    setNotice(null);
    try {
      const res = await api.startStorageSlimOnline();
      if (!aliveRef.current) return;
      if (res.ok) {
        const job = res.online_job;
        trackedOnlineJobRef.current = job?.job_id ?? 'active';
        setStatus((prev) =>
          prev
            ? {
                ...prev,
                state: 'running-online',
                online_job: job ?? {
                  ...prev.online_job,
                  status: 'running',
                },
              }
            : prev,
        );
        return;
      }
      const translate = tRef.current;
      if (res.code === 'slim_in_progress') {
        setNotice({
          tone: 'info',
          title: translate('settings.storageSlim.notices.errorSlimInProgress'),
        });
      } else if (res.code === 'restart_in_progress') {
        setNotice({
          tone: 'warning',
          title: translate('settings.storageSlim.notices.errorRestartInProgress'),
        });
      } else {
        setNotice({
          tone: 'error',
          title: res.error || translate('settings.storageSlim.notices.errorGeneric'),
        });
      }
      void refreshStatusQuietly();
    } catch (err: unknown) {
      if (!aliveRef.current) return;
      setNotice({
        tone: 'error',
        title:
          err instanceof Error && err.message
            ? err.message
            : tRef.current('settings.storageSlim.notices.errorGeneric'),
      });
    } finally {
      actionInFlightRef.current = false;
      if (aliveRef.current) setBusyAction(null);
    }
  }, [api, refreshStatusQuietly, tRef]);

  const handleCancelOnline = useCallback(async () => {
    if (actionInFlightRef.current) return;
    actionInFlightRef.current = true;
    setBusyAction('cancel');
    try {
      const res = await api.cancelStorageSlimOnline();
      if (!aliveRef.current) return;
      if (res.ok && res.online_job) {
        const nextJob = res.online_job;
        if (isTerminalOnlineStatus(nextJob.status)) {
          if (status) {
            applyStatusUpdate(
              {
                ...status,
                state: status.state === 'running-online' ? 'reclaimable' : status.state,
                online_job: nextJob,
              },
              { allowOnlineNotice: true },
            );
          }
          void refreshStatusQuietly();
        } else {
          setStatus((prev) =>
            prev
              ? {
                  ...prev,
                  online_job: nextJob,
                }
              : prev,
          );
        }
      }
    } catch (err: unknown) {
      if (!aliveRef.current) return;
      setNotice({
        tone: 'error',
        title:
          err instanceof Error && err.message
            ? err.message
            : tRef.current('settings.storageSlim.notices.errorGeneric'),
      });
    } finally {
      actionInFlightRef.current = false;
      if (aliveRef.current) setBusyAction(null);
    }
  }, [api, applyStatusUpdate, refreshStatusQuietly, status, tRef]);

  const handleConfirmCompact = useCallback(async () => {
    if (actionInFlightRef.current) return;
    actionInFlightRef.current = true;
    setBusyAction('compact');
    setNotice(null);
    try {
      const res = await api.startStorageSlimCompact();
      if (!aliveRef.current) return;
      if (res.ok) {
        const startedAt = Date.now();
        const record: PendingCompactRecord = {
          jobId: res.compact_job?.job_id ?? null,
          startedAt,
        };
        pendingCompactRef.current = record;
        reconnectStartedAtRef.current = startedAt;
        writePendingCompactRecord(record);
        setConfirmOpen(false);
        setCompactTimedOut(false);
        setReconnectingCompact(true);
        setStatus((prev) =>
          prev
            ? {
                ...prev,
                state: 'compacting',
                compact_job: res.compact_job ?? {
                  ...prev.compact_job,
                  status: 'scheduled',
                  stage: 'scheduled',
                },
              }
            : {
                ...FALLBACK_COMPACTING_STATUS,
                compact_job: res.compact_job ?? FALLBACK_COMPACTING_STATUS.compact_job,
              },
        );
        return;
      }

      setConfirmOpen(false);
      const translate = tRef.current;
      if (res.code === 'insufficient_disk_space') {
        const required = formatStorageBytes(
          res.disk_required_bytes ?? status?.disk_required_bytes ?? 0,
        );
        const freeBytes =
          res.disk_free_bytes !== undefined ? res.disk_free_bytes : status?.disk_free_bytes;
        if (freeBytes == null || !Number.isFinite(freeBytes)) {
          setNotice({
            tone: 'warning',
            title: translate('settings.storageSlim.notices.errorInsufficientDiskUnknown', { required }),
          });
        } else {
          setNotice({
            tone: 'warning',
            title: translate('settings.storageSlim.notices.errorInsufficientDisk', {
              required,
              free: formatStorageBytes(freeBytes),
            }),
          });
        }
      } else if (res.code === 'slim_in_progress') {
        setNotice({
          tone: 'info',
          title: translate('settings.storageSlim.notices.errorSlimInProgress'),
        });
      } else if (res.code === 'restart_in_progress') {
        setNotice({
          tone: 'warning',
          title: translate('settings.storageSlim.notices.errorRestartInProgress'),
        });
      } else if (res.code === 'restart_refused') {
        setNotice({
          tone: 'warning',
          title: translate('settings.storageSlim.notices.errorRestartRefused'),
        });
      } else {
        setNotice({
          tone: 'error',
          title: res.error || translate('settings.storageSlim.notices.errorGeneric'),
        });
      }
      void refreshStatusQuietly();
    } catch (err: unknown) {
      if (!aliveRef.current) return;
      setConfirmOpen(false);
      setNotice({
        tone: 'error',
        title:
          err instanceof Error && err.message
            ? err.message
            : tRef.current('settings.storageSlim.notices.errorGeneric'),
      });
    } finally {
      actionInFlightRef.current = false;
      if (aliveRef.current) setBusyAction(null);
    }
  }, [api, refreshStatusQuietly, status, tRef]);

  const handleRescan = useCallback(async () => {
    if (actionInFlightRef.current) return;
    actionInFlightRef.current = true;
    setBusyAction('rescan');
    try {
      const refreshed = await api.getStorageSlimStatus({ refresh: true, unanswered: 'fail' });
      if (!aliveRef.current) return;
      applyStatusUpdate(refreshed);
    } catch (err: unknown) {
      if (!aliveRef.current) return;
      setNotice({
        tone: 'error',
        title:
          err instanceof Error && err.message
            ? err.message
            : tRef.current('settings.storageSlim.notices.errorGeneric'),
      });
    } finally {
      actionInFlightRef.current = false;
      if (aliveRef.current) setBusyAction(null);
    }
  }, [api, applyStatusUpdate, tRef]);

  const handleRetryReconnect = useCallback(() => {
    const nowMs = Date.now();
    reconnectStartedAtRef.current = nowMs;
    const record: PendingCompactRecord = {
      jobId: pendingCompactRef.current?.jobId ?? null,
      startedAt: nowMs,
    };
    pendingCompactRef.current = record;
    writePendingCompactRecord(record);
    setCompactTimedOut(false);
    setReconnectingCompact(true);
  }, []);

  const handleDismissReconnectTimeout = useCallback(async () => {
    if (actionInFlightRef.current) return;
    actionInFlightRef.current = true;
    pendingCompactRef.current = null;
    writePendingCompactRecord(null);
    setReconnectingCompact(false);
    try {
      const refreshed = await api.getStorageSlimStatus({ refresh: true, unanswered: 'fail' });
      if (!aliveRef.current) return;
      setCompactTimedOut(false);
      applyStatusUpdate(refreshed);
    } catch {
      if (!aliveRef.current) return;
      setCompactTimedOut(false);
      // Server is still unreachable after dismiss: hide the card cleanly instead of
      // re-entering polling (`status.state === 'compacting'`) or freezing on fallback.
      if (!status || status.state === 'compacting') {
        setUnavailable(true);
      }
    } finally {
      actionInFlightRef.current = false;
    }
  }, [api, applyStatusUpdate, status]);

  if (unavailable) return null;

  if (loading && !reconnectingCompact && !compactTimedOut) {
    return (
      <SettingsPanel
        descriptionFullWidth
        title={
          <span className="inline-flex items-center gap-2">
            <Database className="size-3.5 text-mint-ink" />
            {t('settings.storageSlim.title')}
          </span>
        }
        description={t('settings.storageSlim.loading')}
      >
        <div className="grid grid-cols-1 gap-2.5 px-5 py-4 sm:grid-cols-3">
          <div className="h-20 rounded-lg bg-field motion-safe:animate-pulse" />
          <div className="h-20 rounded-lg bg-field motion-safe:animate-pulse" />
          <div className="h-20 rounded-lg bg-field motion-safe:animate-pulse" />
        </div>
      </SettingsPanel>
    );
  }

  const effectiveStatus: StorageSlimStatusResponse =
    reconnectingCompact || compactTimedOut
      ? {
          ...(status ?? FALLBACK_COMPACTING_STATUS),
          state: 'compacting',
        }
      : (status ?? FALLBACK_COMPACTING_STATUS);

  return (
    <StorageSlimmingCardView
      status={effectiveStatus}
      confirmOpen={confirmOpen}
      busyAction={busyAction}
      notice={notice}
      compactTimedOut={compactTimedOut}
      onOpenConfirm={() => setConfirmOpen(true)}
      onCloseConfirm={() => setConfirmOpen(false)}
      onConfirmCompact={() => void handleConfirmCompact()}
      onStartOnline={() => void handleStartOnline()}
      onCancelOnline={() => void handleCancelOnline()}
      onRescan={() => void handleRescan()}
      onDismissNotice={() => setNotice(null)}
      onRetryReconnect={handleRetryReconnect}
      onDismissReconnectTimeout={() => void handleDismissReconnectTimeout()}
    />
  );
};
