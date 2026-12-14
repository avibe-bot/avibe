// Scope selection, selected-session summary, experimental list badge, and off-state
// remembered note for Settings › Experimental › Information cocoon
// (ui/design: settings/source-filter-whitelist/*; docs/plans/vibey-source-filter-session-whitelist.md).
import React from 'react';
import { useTranslation } from 'react-i18next';
import { Bot, ListChecks, MessageSquare, Search, Sparkles, X } from 'lucide-react';
import clsx from 'clsx';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { SegmentedRadio } from '@/components/ui/segmented';
import { useBots } from '@/context/BotsContext';
import { formatRelativeTime } from '@/lib/relativeTime';
import { SettingsPanel } from '../SettingsPrimitives';
import type { SourceFilterScope, SourceFilterSessionEntry } from './sourceFilterApi';
import {
  isEntryEligible,
  sessionBackendDisplayName,
  sessionContextLabel,
  sessionDisplayTitle,
} from './sourceFilterSelection';

/** Scope-aware badge for the Settings › Experimental list row. */
export const ExperimentalScopeBadge: React.FC<{
  enabled: boolean;
  scope: SourceFilterScope;
  selectedCount: number;
  eligibleCount: number;
}> = ({ enabled, scope, selectedCount, eligibleCount }) => {
  const { t } = useTranslation();
  if (!enabled) {
    return <Badge variant="secondary" className="shrink-0">{t('settings.general.appLock.off')}</Badge>;
  }
  if (scope === 'all') {
    return (
      <Badge variant="success" className="shrink-0">
        {t('settings.experimental.sourceFilter.badgeAll')}
      </Badge>
    );
  }
  if (selectedCount === 0) {
    return (
      <Badge variant="warning" className="shrink-0">
        {t('settings.experimental.sourceFilter.badgeEmpty')}
      </Badge>
    );
  }
  if (eligibleCount === 0) {
    return (
      <Badge variant="warning" className="shrink-0">
        {t('settings.experimental.sourceFilter.badgeZeroActive')}
      </Badge>
    );
  }
  return (
    <Badge variant="success" className="shrink-0">
      {t('settings.experimental.sourceFilter.badgeSelected', { count: eligibleCount })}
    </Badge>
  );
};

/** Quiet notice shown under the master switch when off and selected sessions are remembered. */
export const RememberedSelectionNote: React.FC<{
  selectedCount: number;
  eligibleCount: number;
}> = ({ selectedCount, eligibleCount }) => {
  const { t } = useTranslation();
  if (selectedCount <= 0) return null;
  const text = selectedCount === eligibleCount
    ? t('settings.experimental.sourceFilter.rememberedSelected', { count: selectedCount })
    : t('settings.experimental.sourceFilter.rememberedSelectedWithActive', {
        count: selectedCount,
        active: eligibleCount,
      });
  return (
    <div className="flex items-center gap-2 rounded-lg border border-border bg-field px-3.5 py-2.5 text-[12px] text-muted">
      <ListChecks className="size-3.5 shrink-0 text-mint-ink" aria-hidden />
      <span>{text}</span>
    </div>
  );
};

/** Kind + status/backend badges shared between summary rows and picker rows. */
export const SourceFilterSessionBadges: React.FC<{
  entry: SourceFilterSessionEntry;
  /** In the picker, non-Vibey entries explain why they cannot be selected; in the summary, why they are inactive. */
  surface: 'summary' | 'picker';
}> = ({ entry, surface }) => {
  const { t } = useTranslation();
  const unavailable = entry.inactive_reason === 'unavailable' || entry.status === 'unavailable';
  const archived = !unavailable && (entry.inactive_reason === 'archived' || entry.status === 'archived');
  const unsupportedBackend = entry.inactive_reason === 'unsupported_backend' || (!unavailable && !archived && !entry.selectable);
  const isBackground = entry.kind === 'background' || entry.visibility === 'background';
  const backendLabel = sessionBackendDisplayName(entry);

  return (
    <>
      {unavailable && (
        <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
          {t('settings.experimental.sourceFilter.scope.badgeUnavailable')}
        </Badge>
      )}
      {archived && (
        <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
          {t('settings.experimental.sourceFilter.scope.badgeArchived')}
        </Badge>
      )}
      {!unavailable && !archived && entry.kind === 'bot' && (
        <Badge variant="info" className="px-1.5 py-0 text-[10px]">
          <Bot className="size-2.5" aria-hidden />
          {t('settings.experimental.sourceFilter.scope.badgeBot')}
        </Badge>
      )}
      {!unavailable && !archived && isBackground && (
        <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
          {t('settings.experimental.sourceFilter.scope.badgeBackground')}
        </Badge>
      )}
      {unsupportedBackend && (
        <Badge variant={surface === 'summary' ? 'warning' : 'secondary'} className="px-1.5 py-0 text-[10px]">
          {surface === 'summary'
            ? t('settings.experimental.sourceFilter.scope.badgeBackendInactive', { backend: backendLabel })
            : t('settings.experimental.sourceFilter.scope.badgeVibeyOnly', { backend: backendLabel })}
        </Badge>
      )}
    </>
  );
};

export const SessionMetaLine: React.FC<{ entry: SourceFilterSessionEntry }> = ({ entry }) => {
  const { t } = useTranslation();
  const context = sessionContextLabel(entry, t);
  const activeTime = entry.last_active_at ? formatRelativeTime(entry.last_active_at, t) : null;
  const prefix = context && activeTime
    ? t('settings.experimental.sourceFilter.scope.metaPair', { origin: context, time: activeTime })
    : (context ?? activeTime);

  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px] leading-snug text-muted">
      {prefix && <span>{prefix}</span>}
      <span className="font-mono text-[11px] opacity-85">{entry.id}</span>
    </div>
  );
};

const SelectedSessionSummaryRow: React.FC<{
  entry: SourceFilterSessionEntry;
  disabled?: boolean;
  onRemove: (sessionId: string) => void;
}> = ({ entry, disabled, onRemove }) => {
  const { t } = useTranslation();
  const bots = useBots();
  const title = sessionDisplayTitle(entry, t, bots);
  const mutedRow = !isEntryEligible(entry);

  return (
    <div
      data-whitelisted-session={entry.id}
      className="flex items-center justify-between gap-3 border-t border-border px-4 py-3 md:px-5"
    >
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <span className="mt-0.5 grid size-7 shrink-0 place-items-center rounded-md border border-edge bg-field text-muted">
          {entry.kind === 'bot' ? <Bot className="size-3.5 text-cyan-ink" /> : <MessageSquare className="size-3.5" />}
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={clsx('min-w-0 truncate text-[13px] font-medium', mutedRow ? 'text-muted' : 'text-foreground')}>
              {title}
            </span>
            <SourceFilterSessionBadges entry={entry} surface="summary" />
          </div>
          <SessionMetaLine entry={entry} />
        </div>
      </div>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        disabled={disabled}
        aria-label={t('settings.experimental.sourceFilter.scope.removeSession', { title })}
        className="size-8 shrink-0 text-muted hover:text-foreground"
        onClick={() => onRemove(entry.id)}
      >
        <X className="size-3.5" />
      </Button>
    </div>
  );
};

export type SourceFilterScopePanelProps = {
  scope: SourceFilterScope;
  selectedSessions: readonly SourceFilterSessionEntry[];
  selectedCount: number;
  eligibleCount: number;
  saving?: boolean;
  onScopeChange: (scope: SourceFilterScope) => void;
  onOpenPicker: () => void;
  onRemoveSession: (sessionId: string) => void;
};

export const SourceFilterScopePanel: React.FC<SourceFilterScopePanelProps> = ({
  scope,
  selectedSessions,
  selectedCount,
  eligibleCount,
  saving = false,
  onScopeChange,
  onOpenPicker,
  onRemoveSession,
}) => {
  const { t } = useTranslation();
  const hasSelection = selectedCount > 0 || selectedSessions.length > 0;
  const countLabel = selectedCount === eligibleCount
    ? t('settings.experimental.sourceFilter.scope.selectedCount', { count: selectedCount })
    : t('settings.experimental.sourceFilter.scope.selectedWithActiveCount', {
        total: selectedCount,
        active: eligibleCount,
      });

  return (
    <SettingsPanel
      title={t('settings.experimental.sourceFilter.scope.title')}
      description={t('settings.experimental.sourceFilter.scope.description')}
    >
      <div className="flex flex-col gap-3 px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between md:px-5">
        <SegmentedRadio<SourceFilterScope>
          value={scope}
          disabled={saving}
          onChange={onScopeChange}
          ariaLabel={t('settings.experimental.sourceFilter.scope.ariaLabel')}
          options={[
            { id: 'selected', label: t('settings.experimental.sourceFilter.scope.selected') },
            { id: 'all', label: t('settings.experimental.sourceFilter.scope.all') },
          ]}
        />
        {scope === 'selected' && hasSelection && (
          <div className="flex items-center justify-between gap-3 sm:justify-end">
            <span className="text-[12px] text-muted" data-testid="source-filter-selection-count">
              {countLabel}
            </span>
            <Button type="button" variant="outline" size="sm" disabled={saving} onClick={onOpenPicker}>
              <ListChecks className="size-3.5" />
              {t('settings.experimental.sourceFilter.scope.chooseSessions')}
            </Button>
          </div>
        )}
      </div>

      {scope === 'selected' ? (
        hasSelection ? (
          <>
            <div>
              {selectedSessions.map((entry) => (
                <SelectedSessionSummaryRow
                  key={entry.id}
                  entry={entry}
                  disabled={saving}
                  onRemove={onRemoveSession}
                />
              ))}
            </div>
            <div className="border-t border-border bg-surface-wash/60 px-4 py-2.5 text-[11.5px] leading-relaxed text-muted md:px-5">
              {t('settings.experimental.sourceFilter.scope.selectedFootnote')}
            </div>
          </>
        ) : (
          <div className="flex flex-col items-start gap-3 border-t border-border bg-surface-wash/40 px-4 py-4 sm:flex-row sm:items-center sm:justify-between md:px-5">
            <span className="min-w-0 text-[13px] font-medium leading-snug text-foreground">
              {t('settings.experimental.sourceFilter.scope.emptyTitle')}
            </span>
            <Button type="button" variant="brand" size="sm" className="shrink-0" disabled={saving} onClick={onOpenPicker}>
              <Search className="size-3.5" />
              {t('settings.experimental.sourceFilter.scope.chooseSessions')}
            </Button>
          </div>
        )
      ) : (
        <div className="flex items-start gap-2.5 border-t border-border bg-gold/[0.06] px-4 py-3.5 text-[12px] leading-relaxed text-muted md:px-5">
          <Sparkles className="mt-0.5 size-3.5 shrink-0 text-gold-ink" aria-hidden />
          <span>{t('settings.experimental.sourceFilter.scope.allWarning')}</span>
        </div>
      )}
    </SettingsPanel>
  );
};
