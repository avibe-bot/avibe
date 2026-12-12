// Shared diff viewer and outcome pills for the Information cocoon rewrite log
// and Settings › Simple mode live preview.
import React, { useMemo, useState } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, Minus, Plus, ShieldAlert } from 'lucide-react';

import type { RewriteLogOutcome } from './sourceFilterApi';
import { computeBoundedLineDiff } from './sourceFilterLineDiff';

const RAW_PREVIEW_CHAR_LIMIT = 40_000;

export type DiffViewMode = 'side_by_side' | 'unified' | 'before' | 'after';

export const RewriteOutcomeBadge: React.FC<{
  outcome: RewriteLogOutcome;
  compact?: boolean;
}> = ({ outcome, compact = false }) => {
  const { t } = useTranslation();
  const label = t(`settings.experimental.sourceFilter.log.outcome.${outcome}`);

  const toneClass = outcome === 'rewritten'
    ? 'border-mint-border bg-mint-soft text-mint-ink'
    : outcome === 'unchanged'
      ? 'border-border bg-wash text-muted'
      : outcome === 'failed_blocked'
        ? 'border-destructive/35 bg-destructive/10 text-destructive-ink'
        : 'border-gold/40 bg-gold/10 text-gold-ink';

  const Icon = outcome === 'rewritten'
    ? Check
    : outcome === 'unchanged'
      ? Minus
      : outcome === 'failed_blocked'
        ? ShieldAlert
        : AlertTriangle;

  return (
    <span
      className={clsx(
        'inline-flex shrink-0 items-center gap-1 rounded-full border font-semibold',
        compact ? 'px-2 py-0.5 text-[11px]' : 'px-2.5 py-0.5 text-[11.5px]',
        toneClass,
      )}
    >
      <Icon className="size-3 shrink-0" aria-hidden="true" />
      <span>{label}</span>
    </span>
  );
};

const PlainTextBlock: React.FC<{ text: string; label?: string }> = ({ text, label }) => {
  const { t } = useTranslation();
  const truncated = text.length > RAW_PREVIEW_CHAR_LIMIT;
  const shown = truncated ? text.slice(0, RAW_PREVIEW_CHAR_LIMIT) : text;
  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface">
      {label && (
        <div className="border-b border-border bg-wash/60 px-3 py-1.5 text-[11px] font-semibold text-muted">
          {label}
        </div>
      )}
      <pre className="max-h-[520px] overflow-auto whitespace-pre-wrap break-words px-3.5 py-3 font-mono text-[12px] leading-[1.6] text-foreground">
        {shown}
      </pre>
      {truncated && (
        <div className="border-t border-border bg-wash/40 px-3.5 py-1.5 text-[11.5px] text-muted">
          {t('settings.experimental.sourceFilter.log.truncatedNote')}
        </div>
      )}
    </div>
  );
};

export const SourceFilterDiffView: React.FC<{
  beforeText: string;
  afterText: string | null;
  mode: DiffViewMode;
  compact?: boolean;
}> = ({ beforeText, afterText, mode, compact = false }) => {
  const { t } = useTranslation();
  const [expandedFolds, setExpandedFolds] = useState<Record<string, boolean>>({});

  const effectiveAfter = afterText ?? beforeText;
  const diff = useMemo(
    () => (mode === 'side_by_side' || mode === 'unified'
      ? computeBoundedLineDiff(beforeText, effectiveAfter)
      : null),
    [beforeText, effectiveAfter, mode],
  );

  const toggleFold = (id: string) => {
    setExpandedFolds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  if (mode === 'before') {
    return <PlainTextBlock text={beforeText} />;
  }

  if (mode === 'after') {
    return <PlainTextBlock text={effectiveAfter} />;
  }

  if (!diff) return null;

  if (diff.tooLarge) {
    return (
      <div className="space-y-3">
        <div className="rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-gold-ink">
          {t('settings.experimental.sourceFilter.log.diffTooLarge', { lines: diff.totalLines })}
        </div>
        <div className={clsx('grid gap-3', mode === 'side_by_side' ? 'md:grid-cols-2' : 'grid-cols-1')}>
          <PlainTextBlock text={beforeText} label={t('settings.experimental.sourceFilter.log.viewBefore')} />
          <PlainTextBlock text={effectiveAfter} label={t('settings.experimental.sourceFilter.log.viewAfter')} />
        </div>
      </div>
    );
  }

  const fontSize = compact ? 'text-[11.5px]' : 'text-[12px]';

  if (mode === 'side_by_side') {
    return (
      <div className="overflow-hidden rounded-xl border border-border bg-surface">
        <div className="grid grid-cols-2 divide-x divide-border border-b border-border bg-wash/60 text-[11px] font-semibold text-muted">
          <div className="px-3 py-1.5">{t('settings.experimental.sourceFilter.log.viewBefore')}</div>
          <div className="px-3 py-1.5">{t('settings.experimental.sourceFilter.log.viewAfter')}</div>
        </div>
        <div className={clsx('divide-y divide-border/50 font-mono leading-[1.55]', fontSize)}>
          {diff.sideBySide.map((row, idx) => {
            if (row.kind === 'fold') {
              const isExpanded = Boolean(expandedFolds[row.id]);
              if (!isExpanded) {
                return (
                  <button
                    key={row.id}
                    type="button"
                    onClick={() => toggleFold(row.id)}
                    className="flex min-h-10 w-full items-center justify-center bg-wash/50 px-3 py-1.5 font-sans text-[11.5px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
                  >
                    {t('settings.experimental.sourceFilter.log.foldUnchanged', { count: row.count })}
                  </button>
                );
              }
              return (
                <React.Fragment key={row.id}>
                  <button
                    type="button"
                    onClick={() => toggleFold(row.id)}
                    className="flex min-h-8 w-full items-center justify-center bg-wash/40 px-3 py-1 font-sans text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
                  >
                    {t('settings.experimental.sourceFilter.log.collapseUnchanged')}
                  </button>
                  {row.lines.map((line) => (
                    <div key={`${row.id}:${line.beforeLine}`} className="grid grid-cols-2 divide-x divide-border">
                      <div className="min-h-[1.55em] min-w-0 whitespace-pre-wrap break-words px-3 py-1 text-muted">
                        {line.text}
                      </div>
                      <div className="min-h-[1.55em] min-w-0 whitespace-pre-wrap break-words px-3 py-1 text-muted">
                        {line.text}
                      </div>
                    </div>
                  ))}
                </React.Fragment>
              );
            }

            if (row.kind === 'context') {
              return (
                <div key={`ctx-${idx}`} className="grid grid-cols-2 divide-x divide-border">
                  <div className="min-h-[1.55em] min-w-0 whitespace-pre-wrap break-words px-3 py-1 text-muted">
                    {row.text}
                  </div>
                  <div className="min-h-[1.55em] min-w-0 whitespace-pre-wrap break-words px-3 py-1 text-muted">
                    {row.text}
                  </div>
                </div>
              );
            }

            return (
              <div key={`chg-${idx}`} className="grid grid-cols-2 divide-x divide-border">
                <div
                  className={clsx(
                    'flex min-h-[1.55em] min-w-0 items-start gap-1.5 px-3 py-1',
                    row.before !== null ? 'bg-destructive/10 text-destructive-ink' : 'bg-wash/30 text-muted',
                  )}
                >
                  {row.before !== null && (
                    <Minus className="mt-[3px] size-3 shrink-0" aria-hidden="true" />
                  )}
                  <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">
                    {row.before ?? ''}
                  </span>
                </div>
                <div
                  className={clsx(
                    'flex min-h-[1.55em] min-w-0 items-start gap-1.5 px-3 py-1',
                    row.after !== null ? 'bg-mint-soft/85 text-mint-ink' : 'bg-wash/30 text-muted',
                  )}
                >
                  {row.after !== null && (
                    <Plus className="mt-[3px] size-3 shrink-0" aria-hidden="true" />
                  )}
                  <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">
                    {row.after ?? ''}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    );
  }

  // Unified diff view (phone default, optional on desktop).
  return (
    <div className="overflow-hidden rounded-xl border border-border bg-surface">
      <div className={clsx('divide-y divide-border/40 font-mono leading-[1.6]', fontSize)}>
        {diff.unified.map((item, idx) => {
          if (item.kind === 'fold') {
            const isExpanded = Boolean(expandedFolds[item.id]);
            if (!isExpanded) {
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => toggleFold(item.id)}
                  className="flex min-h-11 w-full items-center justify-center bg-wash/50 px-3 py-1.5 font-sans text-[12px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
                >
                  {t('settings.experimental.sourceFilter.log.foldUnchanged', { count: item.count })}
                </button>
              );
            }
            return (
              <React.Fragment key={item.id}>
                <button
                  type="button"
                  onClick={() => toggleFold(item.id)}
                  className="flex min-h-9 w-full items-center justify-center bg-wash/40 px-3 py-1 font-sans text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
                >
                  {t('settings.experimental.sourceFilter.log.collapseUnchanged')}
                </button>
                {item.lines.map((line) => (
                  <div key={`${item.id}:${line.beforeLine}`} className="flex min-h-[1.6em] min-w-0 gap-2 px-3 py-1 text-muted">
                    <span className="w-3 shrink-0" aria-hidden="true" />
                    <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{line.text}</span>
                  </div>
                ))}
              </React.Fragment>
            );
          }

          if (item.kind === 'context') {
            return (
              <div key={`u-ctx-${idx}`} className="flex min-h-[1.6em] min-w-0 gap-2 px-3 py-1 text-muted">
                <span className="w-3 shrink-0" aria-hidden="true" />
                <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{item.text}</span>
              </div>
            );
          }

          const isRemoved = item.kind === 'removed';
          return (
            <div
              key={`u-${item.kind}-${idx}`}
              className={clsx(
                'flex min-h-[1.6em] min-w-0 items-start gap-2 px-3 py-1',
                isRemoved ? 'bg-destructive/10 text-destructive-ink' : 'bg-mint-soft/85 text-mint-ink',
              )}
            >
              {isRemoved
                ? <Minus className="mt-[4px] size-3 shrink-0" aria-hidden="true" />
                : <Plus className="mt-[4px] size-3 shrink-0" aria-hidden="true" />}
              <span className="min-w-0 flex-1 whitespace-pre-wrap break-words">{item.text}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
};
