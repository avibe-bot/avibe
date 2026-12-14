// Desktop Variant A layout primitives for Settings › Experimental › Information cocoon
// (ui/design: settings/source-filter-simple/desktop-simple-filled).
// Composes band-less 128px label-column rows inside the standard 944px Settings column,
// a 3-column tool tile grid, header actions (rewrite log link + save cluster),
// and auto-growing instruction textarea with quiet fixed-rules and timing notes.
import React, { useLayoutEffect, useRef } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { Trans, useTranslation } from 'react-i18next';
import {
  AlertCircle,
  AtSign,
  BookOpen,
  Bot,
  Check,
  ChevronRight,
  Clock,
  Copy,
  FileText,
  Globe,
  History,
  ListChecks,
  Loader2,
  MessageSquare,
  Search,
  Shield,
  SquareTerminal,
  X,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useBots } from '@/context/BotsContext';
import { InfoHint } from '@/components/ui/info-hint';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Textarea } from '@/components/ui/textarea';
import { ToggleSwitch } from '../SettingsPrimitives';
import {
  formatRewriteLogBytes,
  SOURCE_FILTER_PROMPT_MAX_LENGTH,
  sourceFilterGuideUrl,
  type SourceFilterFailurePolicy,
  type SourceFilterHookName,
  type SourceFilterMode,
  type SourceFilterScope,
  type SourceFilterSessionEntry,
  type SourceFilterSimpleTool,
} from './sourceFilterApi';
import {
  isEntryEligible,
  sessionContextLabel,
  sessionDisplayTitle,
} from './sourceFilterSelection';
import { RememberedSelectionNote, SourceFilterSessionBadges } from './SourceFilterScopePanel';


/** Frosted card surface over the Settings glow. */
const GLASS_CARD_CLASS = 'rounded-xl border border-edge bg-surface/80 shadow-elevation-1 backdrop-blur-xl';

export const SourceFilterGlassCard: React.FC<{
  children: React.ReactNode;
  className?: string;
}> = ({ children, className }) => (
  <section className={clsx(GLASS_CARD_CLASS, 'flex flex-col', className)}>
    {children}
  </section>
);

const TOOL_ICONS: Record<SourceFilterSimpleTool, React.ComponentType<{ className?: string }>> = {
  web_search: Search,
  web_fetch: Globe,
  x_search: AtSign,
  read: FileText,
  bash: SquareTerminal,
};

export const VDivider: React.FC = () => (
  <span aria-hidden="true" className="h-6 w-px shrink-0 bg-border" />
);

export const SourceFilterRowLabel: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <span className="text-[13px] font-semibold text-foreground">{children}</span>
);

export const LabelWithHint: React.FC<{
  label: string;
  hint: string;
  className?: string;
}> = ({ label, hint, className }) => (
  <span className={clsx('inline-flex items-center gap-1', className)}>
    <span className="text-[13px] font-semibold text-foreground">{label}</span>
    <InfoHint content={hint} label={hint} hover />
  </span>
);

const QuietLabelHint: React.FC<{ label: string; hint: string }> = ({ label, hint }) => (
  <span className="inline-flex shrink-0 items-center gap-1">
    <span className="text-[12px] font-semibold text-muted">{label}</span>
    <InfoHint content={hint} label={hint} hover />
  </span>
);

/** Label column + content sharing the 128px label grid across the control band and sheet. */
export const SourceFilterRow: React.FC<{
  label: React.ReactNode;
  children: React.ReactNode;
  first?: boolean;
  align?: 'center' | 'start';
}> = ({ label, children, first = false, align = 'start' }) => (
  <div
    className={clsx(
      'grid grid-cols-[128px_minmax(0,1fr)] gap-4 px-5 py-3',
      align === 'center' ? 'items-center' : 'items-start',
      !first && 'border-t border-border',
    )}
  >
    <div className={clsx(align === 'start' && 'pt-1.5')}>{label}</div>
    <div className="min-w-0">{children}</div>
  </div>
);

export interface SourceFilterHeaderActionsProps {
  logSummary: { count: number; bytes: number; maxDays: number } | null;
  logUnavailable: boolean;
  dirty: boolean;
  ready: boolean;
  canSave: boolean;
  saving: boolean;
  onSave: () => void;
}

/** Header action cluster: rewrite log link with count badge + save state + Save button. */
export const SourceFilterHeaderActions: React.FC<SourceFilterHeaderActionsProps> = ({
  logSummary,
  logUnavailable,
  dirty,
  ready,
  canSave,
  saving,
  onSave,
}) => {
  const { t } = useTranslation();
  const logTooltip = logUnavailable
    ? t('settings.experimental.sourceFilter.log.summaryUnavailable')
    : logSummary && logSummary.count > 0
      ? t('settings.experimental.sourceFilter.log.summaryRow', {
        count: logSummary.count,
        bytes: formatRewriteLogBytes(logSummary.bytes),
      })
      : t('settings.experimental.sourceFilter.log.summaryEmpty');

  return (
    <div className="flex items-center gap-3">
      <Button
        asChild
        variant="ghost"
        size="xs"
        className="gap-2 text-muted hover:text-foreground"
        title={logTooltip}
      >
        <Link to="/settings/experimental/source-filter/log">
          <History className="size-3.5" aria-hidden="true" />
          <span className="font-semibold text-foreground">{t('settings.experimental.sourceFilter.log.title')}</span>
          {logUnavailable ? (
            <Badge variant="secondary" className="px-1.5 py-0">
              <AlertCircle className="size-3" aria-hidden="true" />
            </Badge>
          ) : logSummary !== null ? (
            <Badge variant="secondary" className="px-1.5 py-0 tabular-nums">
              {t('settings.experimental.sourceFilter.log.countBadge', { count: logSummary.count })}
            </Badge>
          ) : null}
          <ChevronRight className="size-3.5" aria-hidden="true" />
        </Link>
      </Button>
      <VDivider />
      <div className="flex items-center gap-3">
        {dirty ? (
          <span className="text-[12.5px] font-medium text-gold-ink">{t('settings.experimental.sourceFilter.simple.unsaved')}</span>
        ) : ready ? (
          <span className="inline-flex items-center gap-1 text-[12.5px] text-muted">
            <Check className="size-3.5 text-mint-ink" aria-hidden="true" />
            {t('settings.experimental.sourceFilter.simple.saved')}
          </span>
        ) : null}
        <Button
          type="button"
          variant={canSave ? 'brand' : 'default'}
          disabled={!canSave}
          onClick={onSave}
          className="h-9 min-w-[88px] rounded-lg px-5"
        >
          {saving ? (
            <span className="inline-flex items-center gap-1.5">
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.simple.saving')}</span>
            </span>
          ) : (
            t('settings.experimental.sourceFilter.simple.save')
          )}
        </Button>
      </div>
    </div>
  );
};

const DesktopSessionChip: React.FC<{
  entry: SourceFilterSessionEntry;
  disabled: boolean;
  onRemove: (sessionId: string) => void;
}> = ({ entry, disabled, onRemove }) => {
  const { t } = useTranslation();
  const bots = useBots();
  const title = sessionDisplayTitle(entry, t, bots);
  const origin = sessionContextLabel(entry, t);
  const eligible = isEntryEligible(entry);
  const tooltip = origin ? t('settings.experimental.sourceFilter.scope.metaPair', { origin, time: entry.id }) : entry.id;

  return (
    <span
      data-whitelisted-session={entry.id}
      title={tooltip}
      className={clsx(
        'inline-flex h-8 max-w-[260px] items-center gap-1.5 rounded-full border pl-2.5 pr-1 text-[12.5px] font-medium',
        eligible
          ? 'border-mint/30 bg-mint-soft/60 text-foreground'
          : 'border-border bg-field text-muted',
      )}
    >
      {entry.kind === 'bot' ? (
        <Bot className={clsx('size-3.5 shrink-0', eligible ? 'text-cyan-ink' : 'text-muted')} aria-hidden="true" />
      ) : (
        <MessageSquare className={clsx('size-3.5 shrink-0', eligible ? 'text-mint-ink' : 'text-muted')} aria-hidden="true" />
      )}
      <span className="truncate">{title}</span>
      {!eligible && <SourceFilterSessionBadges entry={entry} surface="summary" />}
      <button
        type="button"
        disabled={disabled}
        aria-label={t('settings.experimental.sourceFilter.scope.removeSession', { title })}
        onClick={() => onRemove(entry.id)}
        className="grid size-6 shrink-0 place-items-center rounded-full text-muted transition hover:bg-wash hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
      >
        <X className="size-3" aria-hidden="true" />
      </button>
    </span>
  );
};

export interface SourceFilterControlBandProps {
  enabled: boolean;
  mode: SourceFilterMode;
  scope: SourceFilterScope;
  selectedSessions: readonly SourceFilterSessionEntry[];
  selectedCount: number;
  eligibleCount: number;
  saving: boolean;
  onToggleEnabled: () => void;
  onModeChange: (next: SourceFilterMode) => void;
  onScopeChange: (next: SourceFilterScope) => void;
  onOpenPicker: () => void;
  onRemoveSession: (sessionId: string) => void;
}

/** Two-row desktop control band: master switch + mode on row 1, scope + session chips on row 2. */
export const SourceFilterControlBand: React.FC<SourceFilterControlBandProps> = ({
  enabled,
  mode,
  scope,
  selectedSessions,
  selectedCount,
  eligibleCount,
  saving,
  onToggleEnabled,
  onModeChange,
  onScopeChange,
  onOpenPicker,
  onRemoveSession,
}) => {
  const { t } = useTranslation();
  const scopeHint = `${t('settings.experimental.sourceFilter.scope.description')} ${t(
    scope === 'selected' ? 'settings.experimental.sourceFilter.scope.selectedFootnote' : 'settings.experimental.sourceFilter.scope.allWarning',
  )}`;

  return (
    <SourceFilterGlassCard>
      <div className="grid grid-cols-[128px_minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 px-5 py-3.5">
        <span className="text-[13px] font-semibold text-foreground">{t('settings.experimental.sourceFilter.use')}</span>
        <ToggleSwitch
          enabled={enabled}
          disabled={saving}
          onClick={onToggleEnabled}
          label={t('settings.experimental.sourceFilter.title')}
        />
        {enabled && (
          <div className="flex items-center gap-2.5">
            <QuietLabelHint label={t('settings.experimental.sourceFilter.mode.title')} hint={t('settings.experimental.sourceFilter.mode.hint')} />
            <SegmentedRadio<SourceFilterMode>
              value={mode}
              disabled={saving}
              onChange={onModeChange}
              ariaLabel={t('settings.experimental.sourceFilter.mode.ariaLabel')}
              className="w-fit"
              options={[
                { id: 'simple', label: t('settings.experimental.sourceFilter.mode.simple') },
                { id: 'scripts', label: t('settings.experimental.sourceFilter.mode.scripts') },
              ]}
            />
          </div>
        )}
        <p className="col-span-2 col-start-2 text-[12px] leading-relaxed text-muted">{t('settings.experimental.sourceFilter.usageNote')}</p>
      </div>

      {!enabled && scope === 'selected' && selectedCount > 0 && (
        <div className="border-t border-border px-5 py-3">
          <RememberedSelectionNote selectedCount={selectedCount} eligibleCount={eligibleCount} />
        </div>
      )}

      {enabled && (
        <div className="grid grid-cols-[128px_minmax(0,1fr)] items-center gap-4 border-t border-border px-5 py-3">
          <LabelWithHint label={t('settings.experimental.sourceFilter.scope.title')} hint={scopeHint} />
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <SegmentedRadio<SourceFilterScope>
              value={scope}
              disabled={saving}
              onChange={onScopeChange}
              ariaLabel={t('settings.experimental.sourceFilter.scope.ariaLabel')}
              className="w-fit"
              options={[
                { id: 'selected', label: t('settings.experimental.sourceFilter.scope.selected') },
                { id: 'all', label: t('settings.experimental.sourceFilter.scope.all') },
              ]}
            />
            {scope === 'selected' && selectedSessions.map((entry) => (
              <DesktopSessionChip
                key={entry.id}
                entry={entry}
                disabled={saving}
                onRemove={onRemoveSession}
              />
            ))}
            {scope === 'selected' && (
              <Button
                type="button"
                variant={selectedSessions.length === 0 ? 'brand' : 'outline'}
                size="xs"
                disabled={saving}
                onClick={onOpenPicker}
                className="h-8 rounded-full"
              >
                <ListChecks className="size-3.5" aria-hidden="true" />
                {t('settings.experimental.sourceFilter.scope.chooseSessions')}
              </Button>
            )}
            {scope === 'selected' && selectedSessions.length === 0 && (
              <span className="text-[12px] text-muted">{t('settings.experimental.sourceFilter.scope.emptyTitle')}</span>
            )}
          </div>
        </div>
      )}
    </SourceFilterGlassCard>
  );
};

const ToolTile: React.FC<{
  tool: SourceFilterSimpleTool;
  selected: boolean;
  disabled: boolean;
  onToggle: (tool: SourceFilterSimpleTool) => void;
}> = ({ tool, selected, disabled, onToggle }) => {
  const { t } = useTranslation();
  const Icon = TOOL_ICONS[tool];
  return (
    <button
      type="button"
      aria-pressed={selected}
      disabled={disabled}
      data-tool-tile={tool}
      onClick={() => onToggle(tool)}
      className={clsx(
        'press-surface flex flex-col gap-2 rounded-lg border px-3.5 py-3 text-left transition',
        selected
          ? 'border-mint/50 bg-mint-soft/60 shadow-decor-sm-mint'
          : 'border-edge bg-surface shadow-elevation-0 hover:border-mint/30 hover:bg-surface-wash',
        disabled && 'cursor-not-allowed opacity-60',
      )}
    >
      <span className="flex items-center gap-2.5">
        <span
          className={clsx(
            'grid size-8 shrink-0 place-items-center rounded-lg transition',
            selected ? 'bg-mint text-primary-foreground shadow-decor-sm-mint' : 'bg-field text-muted',
          )}
        >
          <Icon className="size-4" aria-hidden="true" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-[13.5px] font-semibold leading-tight text-foreground">
            {t(`settings.experimental.sourceFilter.simple.toolNames.${tool}`)}
          </span>
          <code className="truncate font-mono text-[10.5px] leading-tight text-muted">{tool}</code>
        </span>
        <span
          aria-hidden="true"
          className={clsx(
            'grid size-[18px] shrink-0 place-items-center rounded-full transition',
            selected ? 'bg-mint text-primary-foreground' : 'border border-border-strong bg-surface',
          )}
        >
          {selected && <Check className="size-3" strokeWidth={3} />}
        </span>
      </span>
      <span className="text-[12px] leading-snug text-muted">{t(`settings.experimental.sourceFilter.simple.toolDescs.${tool}`)}</span>
    </button>
  );
};

/** 3-column desktop tool tile grid; the free cell after the last tile holds the never-changed note. */
export const SourceFilterToolGrid: React.FC<{
  tools: readonly SourceFilterSimpleTool[];
  selected: readonly SourceFilterSimpleTool[];
  xSearchSupported: boolean;
  disabled: boolean;
  onToggle: (tool: SourceFilterSimpleTool) => void;
}> = ({ tools, selected, xSearchSupported, disabled, onToggle }) => {
  const { t } = useTranslation();
  return (
    <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-3">
      {tools.map((tool) => (
        <ToolTile
          key={tool}
          tool={tool}
          selected={selected.includes(tool)}
          disabled={disabled}
          onToggle={onToggle}
        />
      ))}
      <div
        className={clsx(
          'flex flex-col justify-start gap-1.5 rounded-lg border border-dashed border-border px-3.5 py-3',
          !xSearchSupported && 'lg:col-span-2',
        )}
      >
        <span className="inline-flex items-start gap-1.5 text-[12px] leading-snug text-muted">
          <Shield className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.simple.toolsFootnote')}</span>
        </span>
        {!xSearchSupported && (
          <span className="pl-5 text-[12px] leading-snug text-muted">
            {t('settings.experimental.sourceFilter.simple.xSearchUnsupported')}
          </span>
        )}
      </div>
    </div>
  );
};

export const SourceFilterFailureSegment: React.FC<{
  value: SourceFilterFailurePolicy;
  disabled: boolean;
  onChange: (next: SourceFilterFailurePolicy) => void;
}> = ({ value, disabled, onChange }) => {
  const { t } = useTranslation();
  return (
    <SegmentedRadio<SourceFilterFailurePolicy>
      value={value}
      disabled={disabled}
      onChange={onChange}
      ariaLabel={t('settings.experimental.sourceFilter.simple.failureTitle')}
      className="w-fit"
      options={[
        { id: 'block', label: t('settings.experimental.sourceFilter.simple.failureBlockTitle') },
        { id: 'pass', label: t('settings.experimental.sourceFilter.simple.failurePassTitle') },
      ]}
    />
  );
};

/** Instruction field that starts at Variant A's 84px resting height and grows with its content. */
export const AutoGrowInstructionField: React.FC<{
  value: string;
  disabled: boolean;
  onChange: (next: string) => void;
}> = ({ value, disabled, onChange }) => {
  const { t } = useTranslation();
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.max(84, el.scrollHeight + 2)}px`;
  }, [value]);

  return (
    <Textarea
      ref={textareaRef}
      value={value}
      disabled={disabled}
      maxLength={SOURCE_FILTER_PROMPT_MAX_LENGTH}
      aria-label={t('settings.experimental.sourceFilter.simple.promptTitle')}
      placeholder={t('settings.experimental.sourceFilter.simple.promptPlaceholder')}
      onChange={(event) => onChange(event.target.value)}
      className="min-h-[84px] resize-none overflow-hidden text-[14px] leading-[1.7] disabled:opacity-60"
    />
  );
};

const QuietNote: React.FC<{
  icon: React.ComponentType<{ className?: string }>;
  children: React.ReactNode;
}> = ({ icon: Icon, children }) => (
  <p className="flex items-start gap-2 text-[12px] leading-relaxed text-muted">
    <Icon className="mt-[3px] size-3.5 shrink-0" aria-hidden="true" />
    <span>{children}</span>
  </p>
);

export const SourceFilterInstructionNotes: React.FC = () => {
  const { t } = useTranslation();
  return (
    <div className="grid grid-cols-2 gap-6">
      <QuietNote icon={Shield}>
        <Trans
          i18nKey={'settings.experimental.sourceFilter.simple.fixedRulesInline'}
          values={{
            title: t('settings.experimental.sourceFilter.simple.fixedRulesTitle'),
            body: t('settings.experimental.sourceFilter.simple.fixedRulesBody'),
          }}
          components={{ title: <span className="font-semibold text-foreground/75" /> }}
        />
      </QuietNote>
      <QuietNote icon={Clock}>{t('settings.experimental.sourceFilter.simple.timingNote')}</QuietNote>
    </div>
  );
};

const HOOK_COLUMNS: readonly {
  tools: readonly [SourceFilterSimpleTool] | readonly [SourceFilterSimpleTool, SourceFilterSimpleTool];
  hooks: readonly SourceFilterHookName[];
}[] = [
  { tools: ['web_search'], hooks: ['before_search', 'after_search'] },
  { tools: ['web_fetch'], hooks: ['before_fetch', 'after_fetch'] },
  { tools: ['read', 'bash'], hooks: ['after_read', 'after_bash'] },
];

export interface SourceFilterDesktopScriptsCardProps {
  dir: string;
  copied: boolean;
  onCopy: () => void;
  renderHookRow: (name: SourceFilterHookName) => React.ReactNode;
}

/** Variant A desktop scripts card: folder + guide in the label-column row, 3 full-width hook columns below. */
export const SourceFilterDesktopScriptsCard: React.FC<SourceFilterDesktopScriptsCardProps> = ({
  dir,
  copied,
  onCopy,
  renderHookRow,
}) => {
  const { t, i18n } = useTranslation();

  return (
    <SourceFilterGlassCard>
      <SourceFilterRow
        first
        label={(
          <div className="flex flex-col gap-1.5">
            <SourceFilterRowLabel>{t('settings.experimental.sourceFilter.scripts')}</SourceFilterRowLabel>
            <a
              href={sourceFilterGuideUrl(i18n.language)}
              target="_blank"
              rel="noreferrer"
              className="inline-flex w-fit items-center gap-1 text-[12.5px] font-medium text-cyan-ink hover:underline"
            >
              <BookOpen className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.sourceFilter.guide')}
            </a>
          </div>
        )}
      >
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2 rounded-lg bg-field py-1.5 pl-3.5 pr-1.5">
            <span className="min-w-0 truncate font-mono text-[12px] text-foreground">{dir}</span>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t('settings.experimental.sourceFilter.copyFolder')}
              onClick={onCopy}
              className="size-7 shrink-0 text-muted"
            >
              {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
            </Button>
          </div>
          <span className="pl-3.5 text-[12px] leading-relaxed text-muted">{t('settings.experimental.sourceFilter.scriptsHint')}</span>
        </div>
      </SourceFilterRow>

      <div className="px-5 pb-5 pt-1">
        <div className="grid grid-cols-1 gap-2.5 lg:grid-cols-3">
          {HOOK_COLUMNS.map((col) => {
            const headerLabel = col.tools.length === 2
              ? t('settings.experimental.sourceFilter.scope.metaPair', {
                origin: t(`settings.experimental.sourceFilter.simple.toolNames.${col.tools[0]}`),
                time: t(`settings.experimental.sourceFilter.simple.toolNames.${col.tools[1]}`),
              })
              : t(`settings.experimental.sourceFilter.simple.toolNames.${col.tools[0]}`);
            return (
              <div
                key={col.hooks[0]}
                className="flex flex-col overflow-hidden rounded-lg border border-edge bg-surface shadow-elevation-0 [&_[data-hook]]:px-3.5"
              >
                <div className="flex items-center gap-2 border-b border-border bg-surface-wash/60 px-3.5 py-2">
                  {col.tools.map((tool) => {
                    const Icon = TOOL_ICONS[tool];
                    return <Icon key={tool} className="size-3.5 shrink-0 text-mint-ink" aria-hidden="true" />;
                  })}
                  <span className="truncate text-[12.5px] font-semibold text-foreground">
                    {headerLabel}
                  </span>
                </div>
                {col.hooks.map((name) => (
                  <div key={name} className="border-b border-border last:border-b-0">
                    {renderHookRow(name)}
                  </div>
                ))}
              </div>
            );
          })}
        </div>
      </div>
    </SourceFilterGlassCard>
  );
};
