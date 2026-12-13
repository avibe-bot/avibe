// Context meter bar and change badges for the Context Rewrite editor.
import React from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { Lock, Pencil, Plus, Trash2 } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { CTX_GLASS_CARD } from './contextRewriteStyles';

export type ContextChangeKind = 'edited' | 'deleted' | 'inserted';

export type ContextMeterSegment = {
  id: string;
  label: string;
  tokens: number;
  tone: 'locked' | 'system' | 'conversation';
};

export const ContextChangeBadge: React.FC<{ change: ContextChangeKind }> = ({ change }) => {
  const { t } = useTranslation();
  switch (change) {
    case 'edited':
      return (
        <Badge variant="warning" className="px-1.5 py-0 text-2xs">
          <Pencil className="size-2.5" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.badgeEdited')}
        </Badge>
      );
    case 'deleted':
      return (
        <Badge variant="destructive" className="px-1.5 py-0 text-2xs">
          <Trash2 className="size-2.5" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.badgeDeleted')}
        </Badge>
      );
    case 'inserted':
      return (
        <Badge variant="success" className="px-1.5 py-0 text-2xs">
          <Plus className="size-2.5" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.badgeInserted')}
        </Badge>
      );
  }
};

export interface ContextRewriteMeterProps {
  segments: readonly ContextMeterSegment[];
  changeAt: number | null;
  pendingCount: number;
  counts: { deleted: number; edited: number; inserted: number };
  costLine?: string;
  idleLine?: string;
  dormantNote?: string;
  stale?: boolean;
  totalLabel: string;
}

export const ContextRewriteMeter: React.FC<ContextRewriteMeterProps> = ({
  segments,
  changeAt,
  pendingCount,
  counts,
  costLine,
  idleLine,
  dormantNote,
  stale = false,
  totalLabel,
}) => {
  const { t } = useTranslation();
  const visibleSegments = segments.filter((segment) => segment.tokens > 0);
  return (
    <section
      data-context-meter=""
      className={clsx(CTX_GLASS_CARD, 'flex shrink-0 flex-col gap-2.5 px-4 py-3 md:px-5 md:py-3.5')}
    >
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 text-[12.5px]">
        {pendingCount > 0 ? (
          <span className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 font-semibold text-foreground">
              <span className="size-2 rounded-full bg-gold shadow-glow-dot-gold" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.pendingCount', { count: pendingCount })}
            </span>
            {counts.deleted > 0 && (
              <Badge variant="destructive" className="py-0">
                <Trash2 className="size-3" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.countDeleted', { count: counts.deleted })}
              </Badge>
            )}
            {counts.edited > 0 && (
              <Badge variant="warning" className="py-0">
                <Pencil className="size-3" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.countEdited', { count: counts.edited })}
              </Badge>
            )}
            {counts.inserted > 0 && (
              <Badge variant="success" className="py-0">
                <Plus className="size-3" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.countInserted', { count: counts.inserted })}
              </Badge>
            )}
          </span>
        ) : (
          <span className="text-muted">{idleLine}</span>
        )}
        {costLine && (
          <span
            data-context-cost-line=""
            className={clsx(
              'min-w-0 leading-snug md:truncate md:text-right',
              stale ? 'text-muted' : 'font-medium text-gold-ink',
            )}
          >
            {costLine}
          </span>
        )}
      </div>

      <div className="relative">
        <div className="flex h-2.5 overflow-hidden rounded-full bg-field">
          {visibleSegments.map((segment) => (
            <span
              key={segment.id}
              title={segment.label}
              style={{ flexGrow: segment.tokens }}
              className={clsx(
                'h-full border-r border-surface last:border-r-0',
                segment.tone === 'locked' && 'bg-mint/30',
                segment.tone === 'system' && 'bg-mint/70',
                segment.tone === 'conversation' && 'bg-cyan/55',
              )}
            />
          ))}
        </div>
        {changeAt !== null && (
          <>
            <span
              aria-hidden="true"
              className="absolute inset-y-0 right-0 overflow-hidden rounded-r-full bg-surface"
              style={{ left: `${changeAt * 100}%` }}
            >
              <span className="block h-full w-full bg-gold/55" />
            </span>
            <span
              aria-hidden="true"
              className="absolute -bottom-1 -top-1 w-[3px] -translate-x-1/2 rounded-full bg-gold shadow-glow-dot-gold"
              style={{ left: `${changeAt * 100}%` }}
            />
          </>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted">
        {visibleSegments.map((segment) => (
          <span key={segment.id} className="inline-flex items-center gap-1.5 whitespace-nowrap">
            <span
              aria-hidden="true"
              className={clsx(
                'size-2 rounded-sm',
                segment.tone === 'locked' && 'bg-mint/30',
                segment.tone === 'system' && 'bg-mint/70',
                segment.tone === 'conversation' && 'bg-cyan/55',
              )}
            />
            {segment.tone === 'locked' && <Lock className="-ml-0.5 size-2.5" aria-hidden="true" />}
            {segment.label}
          </span>
        ))}
        <span className="ml-auto tabular-nums">{totalLabel}</span>
      </div>

      {dormantNote && pendingCount > 0 && (
        <p data-context-dormant-note="" className="text-[11.5px] leading-snug text-muted">
          {dormantNote}
        </p>
      )}
    </section>
  );
};
