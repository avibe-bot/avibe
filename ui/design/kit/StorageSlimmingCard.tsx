// Proposed Storage Maintenance & One-Click Slimming card for Settings · Diagnostics
// (ui/design: settings/storage-slimming/*). Uses only shipped Settings primitives, UI
// primitives, and src/index.css tokens. Draft copy moves to src/i18n when this ships.
import React from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Database,
  HardDrive,
  LoaderCircle,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Zap,
} from 'lucide-react';

import { LocalStoreDiagnosticsView } from '@/components/settings/LocalStoreDiagnostics';
import { DiagnosticsSectionTabs } from '@/components/settings/SettingsDiagnosticsPage';
import { SettingsPageShell } from '@/components/settings/SettingsPageShell';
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
import { cn } from '@/lib/utils';

import { useDraft } from './draft';

export type StorageSlimmingState =
  | 'reclaimable'
  | 'low-disk-blocked'
  | 'running-online'
  | 'healthy';

export interface ReclaimableItem {
  id: string;
  zhLabel: string;
  enLabel: string;
  zhDetail: string;
  enDetail: string;
  sizeLabel: string;
}

export interface OnlineProgress {
  percent: number;
  batchesDone: number;
  batchesTotal: number;
  freedLabel: string;
  zhStage: string;
  enStage: string;
}

export interface StorageSlimmingCardProps {
  state: StorageSlimmingState;
  dbSizeLabel: string;
  reclaimableLabel?: string;
  estimatedAfterLabel?: string;
  /** Fraction (0–100) of total DB size that is active data vs reclaimable dead weight. */
  activePercent?: number;
  autoVacuumMode: 'NONE' | 'INCREMENTAL';
  diskFreeLabel: string;
  diskRequiredLabel?: string;
  diskShortfallLabel?: string;
  reclaimableItems?: ReclaimableItem[];
  onlineProgress?: OnlineProgress;
  runningAgentsCount?: number;
  lastAutoSlim?: { zh: string; en: string };
  /** Opens the compact confirmation dialog statically for design review. */
  confirmOpen?: boolean;
}

const MetricCell: React.FC<{
  label: string;
  value: React.ReactNode;
  sublabel: React.ReactNode;
  valueClassName?: string;
}> = ({ label, value, sublabel, valueClassName }) => (
  <div className="flex min-w-0 flex-col gap-1 rounded-lg border border-edge bg-field px-3.5 py-3">
    <span className="text-[11px] font-medium text-muted">{label}</span>
    <span
      className={cn(
        'font-mono text-[18px] font-bold leading-tight tracking-[-0.3px] tabular-nums text-foreground',
        valueClassName,
      )}
    >
      {value}
    </span>
    <span className="text-[11px] leading-snug text-muted">{sublabel}</span>
  </div>
);

export const StorageSlimmingCard: React.FC<StorageSlimmingCardProps> = ({
  state,
  dbSizeLabel,
  reclaimableLabel,
  estimatedAfterLabel,
  activePercent = 60,
  autoVacuumMode,
  diskFreeLabel,
  diskRequiredLabel = '27.0 GB',
  diskShortfallLabel,
  reclaimableItems = [],
  onlineProgress,
  runningAgentsCount = 2,
  lastAutoSlim,
  confirmOpen = false,
}) => {
  const d = useDraft();
  const isLegacy = autoVacuumMode === 'NONE';
  const showBreakdown = (state === 'reclaimable' || state === 'low-disk-blocked') && reclaimableItems.length > 0;
  const clampedActive = Math.max(8, Math.min(96, activePercent));

  const statusBadge = (() => {
    if (state === 'healthy') {
      return (
        <Badge variant="success">
          <CheckCircle2 className="size-3" />
          {d('自动在线回收已开启', 'Incremental reclamation active')}
        </Badge>
      );
    }
    if (state === 'running-online') {
      return (
        <Badge variant="info">
          <LoaderCircle className="size-3 motion-safe:animate-spin" />
          {d('在线清理中', 'Slimming online')}
        </Badge>
      );
    }
    if (state === 'low-disk-blocked') {
      return (
        <Badge variant="warning">
          <AlertTriangle className="size-3" />
          {d('可用空间不足', 'Low disk space')}
        </Badge>
      );
    }
    return (
      <Badge variant="warning">
        {reclaimableLabel
          ? d(`约 ${reclaimableLabel} 可回收`, `~${reclaimableLabel} reclaimable`)
          : d('可整理回收', 'Space reclaimable')}
      </Badge>
    );
  })();

  const panelDescription = (() => {
    if (state === 'healthy') {
      return d(
        '数据库已采用增量在线回收模式，Avibe 每日会在空闲时段自动整理内部空闲页。',
        'Incremental reclamation is active. Avibe tidies internal pages automatically during daily idle periods.',
      );
    }
    if (state === 'running-online') {
      return d(
        '正在后台分批释放数据库内部空闲页，服务与所有会话保持正常运行。',
        'Releasing internal database pages in batches in the background while the service and sessions keep running.',
      );
    }
    return d(
      '旧版 SQLite 状态库在长期运行后会累积未归还的空闲页与历史冗余。整理不会影响聊天记录、搜索或审计数据。',
      'Legacy SQLite state stores accumulate unreturned pages and historical overhead over time. Slimming never deletes chats, search, or audit data.',
    );
  })();

  return (
    <>
      <SettingsPanel
        descriptionFullWidth
        title={
          <span className="inline-flex items-center gap-2">
            <Database className="size-3.5 text-mint-ink" />
            {d('本地数据库存储', 'Local database storage')}
          </span>
        }
        description={panelDescription}
        actions={statusBadge}
      >
        {/* Top metrics strip */}
        <div className="flex flex-col gap-3.5 border-b border-border px-5 py-4">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
            <MetricCell
              label={d('数据库当前大小', 'Database size')}
              value={dbSizeLabel}
              sublabel={
                <span className="inline-flex items-center gap-1.5 font-mono text-[10px]">
                  <span>auto_vacuum:</span>
                  <span className={clsx('font-semibold', isLegacy ? 'text-gold-ink' : 'text-mint-ink')}>
                    {autoVacuumMode}
                  </span>
                </span>
              }
            />

            {state === 'running-online' && onlineProgress ? (
              <MetricCell
                label={d('本次已内部释放', 'Freed internally')}
                value={onlineProgress.freedLabel}
                valueClassName="text-cyan-ink"
                sublabel={d(
                  `已完成 ${onlineProgress.batchesDone} / ${onlineProgress.batchesTotal} 批`,
                  `${onlineProgress.batchesDone} / ${onlineProgress.batchesTotal} batches`,
                )}
              />
            ) : state === 'healthy' ? (
              <MetricCell
                label={d('可回收冗余', 'Reclaimable')}
                value="0 MB"
                valueClassName="text-mint-ink"
                sublabel={d('空间分布健康', 'No dead weight found')}
              />
            ) : (
              <MetricCell
                label={d('预计可回收', 'Reclaimable')}
                value={reclaimableLabel ? `~${reclaimableLabel}` : '—'}
                valueClassName="text-gold-ink"
                sublabel={
                  estimatedAfterLabel
                    ? d(`整理后约 ${estimatedAfterLabel}`, `Est. ~${estimatedAfterLabel} after compact`)
                    : d('可安全释放', 'Safe to reclaim')
                }
              />
            )}

            <MetricCell
              label={d('磁盘可用空间', 'Disk free')}
              value={diskFreeLabel}
              valueClassName={state === 'low-disk-blocked' ? 'text-destructive-ink' : undefined}
              sublabel={
                state === 'low-disk-blocked'
                  ? d(
                      `离线压缩需 ${diskRequiredLabel}${diskShortfallLabel ? ` · 差 ${diskShortfallLabel}` : ''}`,
                      `Needs ${diskRequiredLabel}${diskShortfallLabel ? ` · ${diskShortfallLabel} short` : ''}`,
                    )
                  : state === 'healthy'
                    ? d('空间充足', 'Healthy headroom')
                    : d(`离线压缩需 ${diskRequiredLabel} · 满足`, `Needs ${diskRequiredLabel} · Ready`)
              }
            />
          </div>

          {/* Storage composition bar for reclaimable / blocked states */}
          {(state === 'reclaimable' || state === 'low-disk-blocked') && (
            <div className="flex flex-col gap-1.5">
              <div
                className="flex h-2 w-full overflow-hidden rounded-full bg-field"
                role="img"
                aria-label={d('数据库空间构成', 'Database space composition')}
              >
                <div className="h-full bg-mint" style={{ width: `${clampedActive}%` }} />
                <div className="h-full bg-gold" style={{ width: `${100 - clampedActive}%` }} />
              </div>
              <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-[11px] text-muted">
                <span className="inline-flex items-center gap-1.5">
                  <span className="size-2 rounded-full bg-mint" />
                  {d(
                    `有效数据约 ${estimatedAfterLabel ?? '8.5 GB'}`,
                    `Active data ~${estimatedAfterLabel ?? '8.5 GB'}`,
                  )}
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="size-2 rounded-full bg-gold" />
                  {d(
                    `可回收空间约 ${reclaimableLabel ?? '5.8 GB'}`,
                    `Reclaimable ~${reclaimableLabel ?? '5.8 GB'}`,
                  )}
                </span>
              </div>
            </div>
          )}
        </div>

        {/* Reclaimable breakdown */}
        {showBreakdown && (
          <div className="flex flex-col border-b border-border">
            <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-0.5 border-b border-border/60 bg-surface-2/40 px-5 py-2.5">
              <h3 className="font-mono text-[10px] font-bold uppercase tracking-[0.14em] text-muted">
                {d('可回收空间构成', 'Reclaimable breakdown')}
              </h3>
              <span className="text-[11px] text-muted">
                {d('不删除聊天记录、搜索或 Vault 审计', 'Chats, search & Vault audit untouched')}
              </span>
            </div>
            <div className="flex flex-col divide-y divide-border">
              {reclaimableItems.map((item) => (
                <div
                  key={item.id}
                  className="flex items-start justify-between gap-4 px-5 py-2.5"
                >
                  <div className="flex min-w-0 flex-col gap-0.5">
                    <span className="text-[12.5px] font-medium text-foreground">
                      {d(item.zhLabel, item.enLabel)}
                    </span>
                    <span className="text-[11px] leading-relaxed text-muted">
                      {d(item.zhDetail, item.enDetail)}
                    </span>
                  </div>
                  <span className="shrink-0 pt-0.5 font-mono text-[12px] font-semibold tabular-nums text-foreground">
                    {item.sizeLabel}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Active online slimming progress */}
        {state === 'running-online' && onlineProgress && (
          <div className="flex flex-col gap-3 border-b border-border px-5 py-4">
            <div className="flex items-center justify-between gap-4">
              <div className="flex min-w-0 items-center gap-2 text-[12.5px] font-medium text-foreground">
                <LoaderCircle className="size-3.5 shrink-0 text-cyan-ink motion-safe:animate-spin" />
                <span className="truncate">{d(onlineProgress.zhStage, onlineProgress.enStage)}</span>
              </div>
              <span className="shrink-0 font-mono text-[12px] font-bold tabular-nums text-cyan-ink">
                {onlineProgress.percent}%
              </span>
            </div>
            <div
              className="h-2 w-full overflow-hidden rounded-full bg-field"
              role="progressbar"
              aria-valuenow={onlineProgress.percent}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              <div
                className="h-full rounded-full bg-cyan transition-all"
                style={{ width: `${onlineProgress.percent}%` }}
              />
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted">
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-mint shadow-glow-dot-mint" />
                {d('Avibe 服务正常运行中，Agent 会话不受影响', 'Avibe service running normally; Agent sessions uninterrupted')}
              </span>
              <span className="font-mono text-[10px]">
                {d(
                  `第 ${onlineProgress.batchesDone}/${onlineProgress.batchesTotal} 批`,
                  `Batch ${onlineProgress.batchesDone}/${onlineProgress.batchesTotal}`,
                )}
              </span>
            </div>
          </div>
        )}

        {/* Healthy state maintenance rows */}
        {state === 'healthy' && (
          <>
            <SettingsRow
              tone="success"
              title={d('每日后台自动在线回收', 'Daily automatic background slimming')}
              description={d(
                '系统每日自动在低负载时段按批释放内部空闲页，持续保持数据库紧凑，无需重启服务。',
                'Automatically frees internal pages in batches during daily low-load windows without restarting.',
              )}
              meta={lastAutoSlim ? d(lastAutoSlim.zh, lastAutoSlim.en) : undefined}
              control={
                <Badge variant="success">
                  <Check className="size-3" />
                  {d('已启用', 'Enabled')}
                </Badge>
              }
            />
            <SettingsRow
              title={d('手动检查与整理', 'Manual check')}
              description={d(
                '当前没有可回收的冗余空间。若刚完成大批量会话归档，可随时重新扫描。',
                'Nothing to reclaim right now. You can rescan anytime after heavy session activity.',
              )}
              control={
                <Button type="button" variant="secondary" size="xs">
                  <RefreshCw className="size-3.5" />
                  {d('重新扫描', 'Rescan')}
                </Button>
              }
            />
          </>
        )}

        {/* Action footer for reclaimable */}
        {state === 'reclaimable' && (
          <div className="flex flex-col gap-3 px-5 py-4">
            <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
              <Button type="button" variant="brand" size="sm" className="w-full sm:w-auto">
                <Sparkles className="size-3.5" />
                {d('整理并回收磁盘空间', 'Compact & reclaim disk space')}
              </Button>
              <Button type="button" variant="secondary" size="sm" className="w-full sm:w-auto">
                <Zap className="size-3.5" />
                {d('先在线清理（不重启）', 'Slim online (no restart)')}
              </Button>
            </div>
            <div className="flex flex-col gap-1 text-[11px] leading-relaxed text-muted">
              <p>
                <span className="font-medium text-foreground">{d('整理并回收：', 'Compact & reclaim: ')}</span>
                {d(
                  `需短暂自动重启 Avibe 服务约 1–3 分钟，立刻归还约 ${reclaimableLabel ?? '5.8 GB'} 磁盘空间，并永久开启自动在线回收。`,
                  `Briefly auto-restarts Avibe for ~1–3 min, returns ~${reclaimableLabel ?? '5.8 GB'} to disk immediately, and permanently enables automatic online reclamation.`,
                )}
              </p>
              <p>
                <span className="font-medium text-foreground">{d('先在线清理：', 'Slim online: ')}</span>
                {d(
                  '不中断当前工作与 Agent 会话，先释放内部空闲页以立刻止住文件继续变大。',
                  'Keeps active Agent sessions running and frees internal pages to stop the file from growing further.',
                )}
              </p>
            </div>
          </div>
        )}

        {/* Action footer for low-disk-blocked */}
        {state === 'low-disk-blocked' && (
          <div className="flex flex-col gap-3 px-5 py-4">
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[12px] leading-relaxed"
            >
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
              <div className="flex min-w-0 flex-col gap-0.5">
                <span className="font-semibold text-foreground">
                  {d(
                    `可用空间不足，离线压缩需至少 ${diskRequiredLabel}`,
                    `Not enough free disk space — offline compaction needs at least ${diskRequiredLabel}`,
                  )}
                </span>
                <span className="text-[11px] text-muted">
                  {d(
                    `当前剩余 ${diskFreeLabel}。可先使用下方「在线清理」立刻释放内部页并阻止继续增长；腾出磁盘空间后再执行离线压缩。`,
                    `${diskFreeLabel} free right now. Use online slimming below to free internal pages and stop growth, then compact once disk space is available.`,
                  )}
                </span>
              </div>
            </div>

            <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
              <Button type="button" variant="brand" size="sm" className="w-full sm:w-auto">
                <Zap className="size-3.5" />
                {d('在线清理（不重启、不占额外空间）', 'Slim online (no restart, zero extra space)')}
              </Button>
              <Button type="button" variant="secondary" size="sm" disabled className="w-full sm:w-auto">
                <HardDrive className="size-3.5" />
                {d('整理并回收磁盘空间', 'Compact & reclaim disk space')}
              </Button>
            </div>
          </div>
        )}

        {/* Action footer for running-online */}
        {state === 'running-online' && (
          <div className="flex flex-col gap-3 px-5 py-3.5 sm:flex-row sm:items-center sm:justify-between">
            <p className="text-[11px] leading-relaxed text-muted">
              {d(
                '清理过程可随时安全取消，已释放的内部页会保留；你也可以直接离开本页。',
                'Safe to cancel anytime — freed internal pages are kept, and you can leave this page.',
              )}
            </p>
            <Button type="button" variant="secondary" size="xs" className="w-full shrink-0 sm:w-auto">
              {d('取消清理', 'Cancel')}
            </Button>
          </div>
        )}
      </SettingsPanel>

      {/* Confirmation dialog for offline compaction */}
      {confirmOpen && (
        <Dialog open>
          <DialogContent
            className="max-w-lg content-start"
            closeLabel={d('关闭', 'Close')}
          >
            <DialogHeader>
              <DialogTitle className="text-balance">
                {d('整理并回收磁盘空间？', 'Compact and reclaim disk space?')}
              </DialogTitle>
              <DialogDescription>
                <KeptTail
                  text={d(
                    `预计向系统归还约 ${reclaimableLabel ?? '5.8 GB'} 磁盘空间，并一次性切换为自动在线回收模式。`,
                    `Expected to return ~${reclaimableLabel ?? '5.8 GB'} to disk and permanently enable automatic online reclamation.`,
                  )}
                />
              </DialogDescription>
            </DialogHeader>

            {/* Safety guarantee callout */}
            <div className="flex items-start gap-2.5 rounded-lg border border-mint/35 bg-mint-soft px-3.5 py-3">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-mint-ink" />
              <div className="flex min-w-0 flex-col gap-0.5">
                <span className="text-[12.5px] font-semibold text-foreground">
                  {d(
                    '不删除任何聊天记录、搜索索引或 Vault 审计记录',
                    'Zero loss of chats, search indexes, or Vault audit records',
                  )}
                </span>
                <span className="text-[11px] leading-relaxed text-muted">
                  {d(
                    '仅清理历史残留签名、重复缓存与旧版冗余索引，并压缩空闲页，全部业务数据原样保留。',
                    'Only removes residual signatures, duplicate caches, and legacy indexes while compacting free pages; all user data stays intact.',
                  )}
                </span>
              </div>
            </div>

            {/* Live preflight checks */}
            <div className="flex flex-col divide-y divide-border overflow-hidden rounded-lg border border-border bg-field/60">
              <div className="flex items-start gap-3 px-3.5 py-2.5">
                <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-mint-ink" />
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12.5px] font-medium text-foreground">
                      {d('磁盘空间预检', 'Disk space check')}
                    </span>
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-[11px] text-muted tabular-nums">
                        {d(`${diskFreeLabel} 可用 / 需 ${diskRequiredLabel}`, `${diskFreeLabel} free / ${diskRequiredLabel} req`)}
                      </span>
                      <Badge variant="success" className="px-2 py-0 text-[10px]">
                        {d('通过', 'Pass')}
                      </Badge>
                    </div>
                  </div>
                  <span className="text-[11px] leading-relaxed text-muted">
                    {d(
                      '压缩时会创建临时副本确保断电安全，完成后自动清理临时文件。',
                      'Creates a crash-safe temporary copy during compaction and removes it automatically afterward.',
                    )}
                  </span>
                </div>
              </div>

              <div className="flex items-start gap-3 px-3.5 py-2.5">
                <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12.5px] font-medium text-foreground">
                      {d('服务与运行中的 Agent 将短暂重启', 'Service & running agents will briefly restart')}
                    </span>
                    <Badge variant="warning" className="px-2 py-0 text-[10px]">
                      {d('约 1–3 分钟', '~1–3 min')}
                    </Badge>
                  </div>
                  <span className="text-[11px] leading-relaxed text-muted">
                    {d(
                      `当前有 ${runningAgentsCount} 个运行中的 Agent 会话。整理期间 Avibe 服务与 Web UI 会暂停约 1–3 分钟，完成后自动重新启动并恢复连接。`,
                      `${runningAgentsCount} Agent sessions are currently active. Avibe and the Web UI will pause for ~1–3 min, then restart automatically.`,
                    )}
                  </span>
                </div>
              </div>

              <div className="flex items-start gap-3 px-3.5 py-2.5">
                <Sparkles className="mt-0.5 size-4 shrink-0 text-cyan-ink" />
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="text-[12.5px] font-medium text-foreground">
                    {d('一次性切换为自动在线回收', 'One-time switch to automatic online reclamation')}
                  </span>
                  <span className="text-[11px] leading-relaxed text-muted">
                    {d(
                      '数据库将从 auto_vacuum=NONE 永久切换为 INCREMENTAL，之后每日在后台自动回收，不再需要手动停机压缩。',
                      'Switches auto_vacuum from NONE to INCREMENTAL permanently so future reclamation runs automatically online.',
                    )}
                  </span>
                </div>
              </div>
            </div>

            <DialogFooter className="pt-1">
              <Button type="button" variant="ghost" size="sm">
                {d('取消', 'Cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm">
                <Sparkles className="size-3.5" />
                {d('开始整理并重启', 'Compact & restart')}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </>
  );
};

export const DiagnosticsStoragePreview: React.FC<StorageSlimmingCardProps> = (props) => {
  const { t } = useTranslation();
  return (
    <SettingsPageShell
      activeTab="diagnostics"
      title={t('settings.diagnosticsTitle')}
      subtitle={t('settings.diagnosticsSubtitle')}
    >
      <DiagnosticsSectionTabs />
      <StorageSlimmingCard {...props} />
      <LocalStoreDiagnosticsView persistence="granted" bytes={48_300_000} />
    </SettingsPageShell>
  );
};
