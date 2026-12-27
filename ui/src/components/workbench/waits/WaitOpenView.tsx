import { useEffect, useRef, useState } from 'react';
import {
  ArrowLeft,
  ChevronDown,
  ChevronRight,
  Clock,
  Eye,
  Loader2,
  MessageSquareOff,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { useSkeletonHandover } from '@/components/ui/skeleton-handover';
import { cn } from '@/lib/utils';
import type { WaitDoesItem, WaitOpenViewModel } from './waitsModel';
import { WaitFact, WaitGroupCard, WaitSectionTitle } from './WaitsPrimitives';

export type WaitRunNowFeedback =
  | { kind: 'started'; runId?: string }
  | { kind: 'queued'; runId?: string }
  | { kind: 'error'; message: string };

export interface WaitOpenViewProps {
  /** Resolved view model, or null while loading / on error. */
  model: WaitOpenViewModel | null;
  loading?: boolean;
  runsLoading?: boolean;
  /** Error message when recent runs failed to load (never falls back to 「还没有跑过」). */
  runsError?: string | null;
  error?: string | null;
  onRetry?: () => void;
  /** Back action on phone (or close action on desktop when passed). */
  onBack?: () => void;
  /** Whether the back button stays phone-only (`lg:hidden`) or always visible. */
  backMobileOnly?: boolean;
  /** Move keyboard focus to the opened item's title on mount (for phone view handoff). */
  autoFocusTitle?: boolean;
  /** Whether the current viewer may pause, resume, run now, or delete. */
  canEdit?: boolean;
  mutating?: boolean;
  runningNow?: boolean;
  runNowFeedback?: WaitRunNowFeedback | null;
  actionError?: string | null;
  onTogglePause?: () => void;
  onRunNow?: () => void;
  onDelete?: () => void | Promise<void>;
  /** Initial expanded state of the 「更多」 read-only details section (false in app). */
  defaultMoreOpen?: boolean;
}

const LONG_TEXT_CHARS = 240;
const LONG_TEXT_LINES = 4;

function isLongText(text: string): boolean {
  if (text.length > LONG_TEXT_CHARS) return true;
  let lines = 1;
  for (let i = 0; i < text.length; i += 1) {
    if (text.charCodeAt(i) === 10) {
      lines += 1;
      if (lines > LONG_TEXT_LINES) return true;
    }
  }
  return false;
}

function CollapsibleDoesFact({ item }: { item: WaitDoesItem }) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const long = isLongText(item.text);
  return (
    <WaitFact label={item.label}>
      <div className="flex flex-col gap-1.5">
        <div
          className={cn(
            'whitespace-pre-wrap break-words',
            item.mono ? 'break-all font-mono text-xs' : 'text-sm',
            long && !expanded && 'line-clamp-4',
          )}
        >
          {item.text}
        </div>
        {long ? (
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            className="self-start text-xs font-medium text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t(expanded ? 'waits.open.collapse' : 'waits.open.expand')}
          </button>
        ) : null}
      </div>
    </WaitFact>
  );
}

function WaitOpenSkeleton() {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex w-full flex-col gap-4">
      <div className="flex items-center gap-3">
        <Skeleton className="size-10 rounded-full" />
        <div className="flex min-w-0 flex-1 flex-col gap-1.5">
          <Skeleton className="h-5 w-48" />
          <Skeleton className="h-4 w-20" />
        </div>
      </div>
      <div className="card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        {[1, 2, 3].map((idx) => (
          <div key={idx} className="flex items-center gap-3 px-3.5 py-3">
            <Skeleton className="h-3.5 w-16" />
            <Skeleton className="h-4 w-44" />
          </div>
        ))}
      </div>
      <div className="card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        {[1, 2, 3].map((idx) => (
          <div key={idx} className="flex items-center justify-between px-3.5 py-2.5">
            <Skeleton className="h-4 w-28" />
            <Skeleton className="h-3.5 w-12" />
          </div>
        ))}
      </div>
    </SkeletonShimmer>
  );
}

export function WaitOpenView({
  model,
  loading = false,
  runsLoading = false,
  runsError = null,
  error = null,
  onRetry,
  onBack,
  backMobileOnly = true,
  autoFocusTitle = false,
  canEdit = true,
  mutating = false,
  runningNow = false,
  runNowFeedback = null,
  actionError = null,
  onTogglePause,
  onRunNow,
  onDelete,
  defaultMoreOpen = false,
}: WaitOpenViewProps) {
  const { t } = useTranslation();
  const [moreOpen, setMoreOpen] = useState(defaultMoreOpen);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const titleRef = useRef<HTMLHeadingElement | null>(null);
  const focusedIdRef = useRef<string | null>(null);

  const showingSkeleton = loading && !model;
  const handoverClass = useSkeletonHandover(showingSkeleton);
  const modelKey = model ? `${model.kind}:${model.id}` : null;

  useEffect(() => {
    if (!autoFocusTitle || !modelKey || focusedIdRef.current === modelKey) return;
    focusedIdRef.current = modelKey;
    titleRef.current?.focus({ preventScroll: true });
  }, [autoFocusTitle, modelKey]);

  const backButton = onBack ? (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      onClick={onBack}
      className={cn(
        '-ml-1 h-auto gap-1.5 self-start px-1 py-0.5 text-xs font-medium text-muted hover:bg-transparent hover:text-foreground',
        backMobileOnly && 'lg:hidden',
      )}
    >
      <ArrowLeft className="size-3.5" />
      {t('common.back')}
    </Button>
  ) : null;

  if (showingSkeleton) {
    return (
      <div className="flex w-full flex-col gap-3">
        {backButton}
        <WaitOpenSkeleton />
      </div>
    );
  }

  if (!model) {
    return (
      <div className="flex w-full flex-col gap-3">
        {backButton}
        <div className="flex flex-col items-start gap-3 rounded-xl border border-edge bg-surface px-4 py-5 shadow-elevation-0">
          <p className="text-sm text-destructive-ink">{error || t('waits.open.loadError')}</p>
          {onRetry ? (
            <Button type="button" variant="secondary" size="xs" onClick={onRetry}>
              {t('waits.action.retry')}
            </Button>
          ) : null}
        </div>
      </div>
    );
  }

  const Icon = model.kind === 'task' ? Clock : Eye;
  const ownerRowContent = (
    <div className="flex items-center gap-3 px-3.5 py-2.5">
      <span className="flex w-20 shrink-0 items-center text-xs text-muted">
        {t('waits.open.owner')}
      </span>
      {model.owner.bot ? (
        <BotAvatar avatar={model.owner.bot.avatar} name={model.owner.label} size={24} inList />
      ) : model.owner.deleted ? (
        <MessageSquareOff aria-hidden="true" className="size-4 shrink-0 text-muted" />
      ) : null}
      <span
        className={cn(
          'min-w-0 flex-1 truncate text-sm',
          model.owner.deleted || model.owner.unbound ? 'text-muted' : 'text-foreground',
        )}
      >
        {model.owner.label}
      </span>
      {model.owner.linkTo ? (
        <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
      ) : null}
    </div>
  );

  const deleteConfirmKey =
    model.kind === 'task' ? 'harness.row.deleteConfirmTask' : 'harness.row.deleteConfirmWatch';

  return (
    <div data-wait-open="" className={cn('flex w-full flex-col gap-4', handoverClass)}>
      {backButton}

      {error ? (
        <div className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink">
          <span>{error}</span>
          {onRetry ? (
            <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
              {t('waits.action.retry')}
            </Button>
          ) : null}
        </div>
      ) : null}

      {/* 1. Name and kind */}
      <div className="flex items-center gap-3">
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-muted">
          <Icon aria-hidden="true" className="size-5" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2
            ref={titleRef}
            tabIndex={-1}
            className="break-words text-lg font-bold leading-snug text-foreground focus:outline-none"
          >
            {model.name}
          </h2>
          <span className="text-sm text-muted">{model.kindLabel}</span>
        </div>
      </div>

      {/* 2, 3, 4. When, Owner, What it does */}
      <WaitGroupCard>
        <WaitFact label={t('waits.open.when')}>
          {model.whenLines.map((line, index) => (
            <span key={`${index}:${line}`} className="block">
              {line}
            </span>
          ))}
          {model.rawSchedule ? (
            <span className="mt-0.5 block font-mono text-xs text-muted">{model.rawSchedule}</span>
          ) : null}
        </WaitFact>

        {model.owner.linkTo ? (
          <Link
            to={model.owner.linkTo}
            className="block transition-colors hover:bg-foreground/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
          >
            {ownerRowContent}
          </Link>
        ) : (
          <div>{ownerRowContent}</div>
        )}

        {model.does.map((item) => (
          <CollapsibleDoesFact key={item.label} item={item} />
        ))}
      </WaitGroupCard>

      {/* 5. Recent runs (last 5) */}
      <section className="flex flex-col gap-1.5">
        <WaitSectionTitle>{t('waits.open.lastRuns')}</WaitSectionTitle>
        {runsLoading && model.recentRuns.length === 0 ? (
          <SkeletonShimmer
            label={t('common.loading')}
            className="card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
          >
            {[1, 2, 3].map((idx) => (
              <div key={idx} className="flex min-h-10 items-center justify-between px-3.5 py-2">
                <Skeleton className="h-4 w-24" />
                <Skeleton className="h-3.5 w-10" />
              </div>
            ))}
          </SkeletonShimmer>
        ) : model.recentRuns.length > 0 ? (
          <>
            {runsError ? (
              <div className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink">
                <span>{runsError}</span>
                {onRetry ? (
                  <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
                    {t('waits.action.retry')}
                  </Button>
                ) : null}
              </div>
            ) : null}
            <WaitGroupCard>
              {model.recentRuns.map((run) => (
                <Link
                  key={run.id}
                  to={run.to}
                  className="flex min-h-10 items-center gap-3 px-3.5 py-2 transition-colors hover:bg-foreground/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                >
                  <span className="min-w-0 flex-1 truncate text-sm text-foreground">{run.when}</span>
                  <span
                    className={cn(
                      'shrink-0 text-xs',
                      run.tone === 'failed'
                        ? 'text-destructive-ink'
                        : run.tone === 'active'
                          ? 'text-mint-ink'
                          : 'text-muted',
                    )}
                  >
                    {run.statusLabel}
                  </span>
                  <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
                </Link>
              ))}
            </WaitGroupCard>
          </>
        ) : runsError ? (
          <div className="flex items-center justify-between gap-2 rounded-xl border border-edge bg-surface px-3.5 py-3 text-xs text-destructive-ink shadow-elevation-0">
            <span>{runsError}</span>
            {onRetry ? (
              <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
                {t('waits.action.retry')}
              </Button>
            ) : null}
          </div>
        ) : (
          <div className="rounded-xl border border-edge bg-surface px-3.5 py-3 text-sm text-muted shadow-elevation-0">
            {t('waits.open.noRuns')}
          </div>
        )}
      </section>

      {/* 6. Why it stopped or failed */}
      {model.why ? (
        <section className="flex flex-col gap-1.5">
          <WaitSectionTitle>{t('waits.open.why')}</WaitSectionTitle>
          <div
            className={cn(
              'flex flex-col gap-2.5 rounded-xl border bg-surface px-4 py-3 shadow-elevation-0',
              model.why.tone === 'error' ? 'border-pink/40' : 'border-edge',
            )}
          >
            <p
              className={cn(
                'text-sm leading-relaxed',
                model.why.tone === 'error' ? 'text-destructive-ink' : 'text-foreground',
              )}
            >
              {model.why.summary}
            </p>
            {model.why.technicalDetails ? (
              <details
                key={`${model.kind}:${model.id}`}
                className="group min-w-0 rounded-lg border border-edge bg-field px-2.5 py-1.5"
              >
                <summary className="flex cursor-pointer list-none items-center gap-1.5 text-xs font-medium text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
                  <ChevronRight
                    aria-hidden="true"
                    className="size-3.5 shrink-0 transition-transform group-open:rotate-90"
                  />
                  {t('harness.detail.technicalDetails')}
                </summary>
                <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words border-t border-border pt-2 font-mono text-[11px] text-muted">
                  {model.why.technicalDetails}
                </pre>
              </details>
            ) : null}
          </div>
        </section>
      ) : null}

      {/* 7, 8, 9. Actions: Pause/Resume, Run now, Delete */}
      {canEdit ? (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap gap-2">
            {model.pauseAction ? (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={mutating || (model.pauseAction === 'resume' && model.resumeBlocked)}
                onClick={onTogglePause}
              >
                {mutating ? <Loader2 className="size-3.5 animate-spin" /> : null}
                {t(model.pauseAction === 'pause' ? 'waits.action.pause' : 'waits.action.resume')}
              </Button>
            ) : null}

            {model.canRunNow ? (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={runningNow || mutating}
                onClick={onRunNow}
              >
                {runningNow ? <Loader2 className="size-3.5 animate-spin" /> : null}
                {t(runningNow ? 'waits.action.runningNow' : 'waits.action.runNow')}
              </Button>
            ) : null}

            {onDelete ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={mutating}
                onClick={() => setConfirmDeleteOpen(true)}
                className="text-destructive-ink hover:text-destructive-ink"
              >
                {t('harness.row.delete')}
              </Button>
            ) : null}
          </div>

          {runNowFeedback ? (
            <p
              role="status"
              className={cn(
                'px-0.5 text-xs leading-relaxed',
                runNowFeedback.kind === 'error' ? 'text-destructive-ink' : 'text-muted',
              )}
            >
              {runNowFeedback.kind === 'started'
                ? t('waits.action.runStarted')
                : runNowFeedback.kind === 'queued'
                  ? t('waits.action.runQueued')
                  : runNowFeedback.message}
            </p>
          ) : null}

          {actionError ? (
            <p role="alert" className="px-0.5 text-xs leading-relaxed text-destructive-ink">
              {actionError}
            </p>
          ) : null}
        </div>
      ) : null}

      {/* 10. More (expandable, read-only) */}
      <section className="flex flex-col gap-1.5">
        <WaitGroupCard>
          <button
            type="button"
            aria-expanded={moreOpen}
            onClick={() => setMoreOpen((prev) => !prev)}
            className="flex min-h-11 w-full items-center gap-3 px-3.5 py-2.5 text-left transition-colors hover:bg-foreground/[0.03] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
          >
            <span className="min-w-0 flex-1 text-sm font-medium text-foreground">
              {t('waits.open.more')}
            </span>
            {moreOpen ? (
              <ChevronDown aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
            ) : (
              <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
            )}
          </button>
          {moreOpen
            ? model.more.map((fact) => (
                <WaitFact key={fact.label} label={fact.label}>
                  {fact.linkTo ? (
                    <Link
                      to={fact.linkTo}
                      className="inline-flex items-center gap-1 break-words text-foreground underline-offset-2 hover:underline"
                    >
                      <span>{fact.value}</span>
                      <ChevronRight aria-hidden="true" className="size-3.5 shrink-0 text-muted/70" />
                    </Link>
                  ) : (
                    <span
                      className={cn(
                        'break-words',
                        fact.mono && 'break-all font-mono text-xs',
                        fact.tone === 'failure' ? 'text-destructive-ink' : 'text-foreground',
                      )}
                    >
                      {fact.value}
                    </span>
                  )}
                </WaitFact>
              ))
            : null}
        </WaitGroupCard>
      </section>

      {onDelete ? (
        <ConfirmDialog
          open={confirmDeleteOpen}
          onOpenChange={setConfirmDeleteOpen}
          title={t('harness.row.delete')}
          description={t(deleteConfirmKey, { name: model.name })}
          confirmLabel={t('harness.row.delete')}
          destructive
          onConfirm={async () => {
            await onDelete();
            setConfirmDeleteOpen(false);
          }}
        />
      ) : null}
    </div>
  );
}
