// Desktop right-column live "Recent rewrites" panel on Settings › Experimental › Information cocoon.
// Shows the last 5 rewrite log entries and expands the selected one inline as a
// compact side-by-side 改写前 | 改写后 diff (or failure reason card). Bodies are held
// only for the currently selected open entry and discarded on unmount.
import React, { useEffect, useState } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowUpRight, Loader2, ShieldAlert } from 'lucide-react';

import {
  formatRewriteLogBytes,
  sourceFilterLogApi,
  type RewriteLogEntry,
  type RewriteLogMetadata,
} from './sourceFilterApi';
import { RewriteOutcomeBadge, SourceFilterDiffView } from './SourceFilterDiffView';
import {
  formatElapsedSeconds,
  formatLogTimestamp,
  formatRewriteNextStep,
  formatRewriteReason,
  toolDisplayLabel,
} from './sourceFilterFormat';

export interface SourceFilterRecentPanelProps {
  entries: RewriteLogMetadata[];
  summary: { count: number; bytes: number; maxDays: number } | null;
  loading: boolean;
  unavailable: boolean;
  sessionTitles: Record<string, string>;
}

const MetaDot: React.FC = () => (
  <span className="size-1 shrink-0 rounded-full bg-border-strong" aria-hidden="true" />
);

export const SourceFilterRecentPanel: React.FC<SourceFilterRecentPanelProps> = ({
  entries,
  summary,
  loading,
  unavailable,
  sessionTitles,
}) => {
  const { t, i18n } = useTranslation();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detailState, setDetailState] = useState<{
    id: string;
    entry: RewriteLogEntry | null;
  } | null>(null);

  const effectiveSelectedId = selectedId && entries.some((entry) => entry.id === selectedId)
    ? selectedId
    : (entries[0]?.id ?? null);

  useEffect(() => {
    if (!effectiveSelectedId) return;
    const controller = new AbortController();
    void sourceFilterLogApi
      .detail(effectiveSelectedId, controller.signal)
      .then((entry) => {
        if (!controller.signal.aborted) {
          setDetailState({ id: effectiveSelectedId, entry });
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setDetailState({ id: effectiveSelectedId, entry: null });
        }
      });
    return () => {
      controller.abort();
    };
  }, [effectiveSelectedId]);

  const selectedMeta = entries.find((entry) => entry.id === effectiveSelectedId) ?? null;
  const detailLoading = Boolean(effectiveSelectedId && detailState?.id !== effectiveSelectedId);
  const detail = effectiveSelectedId && detailState?.id === effectiveSelectedId ? detailState.entry : null;

  return (
    <section className="flex flex-col rounded-2xl border border-border bg-surface p-4">
      <div className="flex items-start justify-between gap-2 pb-3">
        <div className="min-w-0">
          <h2 className="text-[14px] font-semibold text-foreground">
            {t('settings.experimental.sourceFilter.log.recentTitle')}
          </h2>
          <p className="mt-0.5 text-[12px] text-muted">
            {unavailable
              ? t('settings.experimental.sourceFilter.log.summaryUnavailable')
              : summary && summary.count > 0
                ? t('settings.experimental.sourceFilter.log.summaryFull', {
                  count: summary.count,
                  bytes: formatRewriteLogBytes(summary.bytes),
                  days: summary.maxDays,
                })
                : t('settings.experimental.sourceFilter.log.summaryEmpty')}
          </p>
        </div>
        <Link
          to="/settings/experimental/source-filter/log"
          className="inline-flex min-h-9 shrink-0 items-center gap-1 rounded-lg px-2.5 text-[12px] font-medium text-mint-ink transition hover:bg-mint-soft"
        >
          <span>{t('settings.experimental.sourceFilter.log.viewAll')}</span>
          <ArrowUpRight className="size-3.5" aria-hidden="true" />
        </Link>
      </div>

      {loading && entries.length === 0 ? (
        <div className="flex items-center justify-center gap-2 py-8 text-[12.5px] text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('settings.experimental.sourceFilter.log.loadingDetail')}</span>
        </div>
      ) : entries.length === 0 ? (
        <p className="rounded-xl border border-dashed border-border bg-wash/30 px-3.5 py-6 text-center text-[12.5px] leading-relaxed text-muted">
          {t('settings.experimental.sourceFilter.log.emptyList')}
        </p>
      ) : (
        <div className="space-y-3">
          <div className="divide-y divide-border/70 overflow-hidden rounded-xl border border-border bg-background">
            {entries.slice(0, 5).map((entry) => {
              const active = entry.id === effectiveSelectedId;
              const sessionTitle = sessionTitles[entry.session_id] ?? entry.session_id;
              return (
                <button
                  key={entry.id}
                  type="button"
                  onClick={() => setSelectedId(entry.id)}
                  className={clsx(
                    'flex min-h-11 w-full items-center justify-between gap-2.5 px-3 py-2 text-left transition',
                    active ? 'bg-mint-soft/55' : 'hover:bg-wash/50',
                  )}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="shrink-0 rounded bg-wash px-1.5 py-0.5 text-[11px] font-medium text-foreground">
                        {toolDisplayLabel(entry.tool, t)}
                      </span>
                      <span className="truncate text-[12.5px] font-medium text-foreground">
                        {sessionTitle}
                      </span>
                    </div>
                    <div className="mt-0.5 flex flex-nowrap items-center gap-x-2 text-[11px] text-muted">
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

          {selectedMeta && (
            <div className="space-y-2.5 pt-1">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-muted">
                <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                  <span className="font-medium text-foreground">{toolDisplayLabel(selectedMeta.tool, t)}</span>
                  <MetaDot />
                  <span>{formatLogTimestamp(selectedMeta.created_at, i18n.language)}</span>
                  <MetaDot />
                  <span>{formatElapsedSeconds(selectedMeta.elapsed_ms, t, 'long')}</span>
                </div>
                <Link
                  to={`/settings/experimental/source-filter/log/${encodeURIComponent(selectedMeta.id)}`}
                  className="text-[12px] font-medium text-mint-ink hover:underline"
                >
                  {t('settings.experimental.sourceFilter.log.viewDiff')}
                </Link>
              </div>

              {detailLoading ? (
                <div className="flex items-center justify-center gap-2 rounded-xl border border-border bg-background py-8 text-[12px] text-muted">
                  <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                  <span>{t('settings.experimental.sourceFilter.log.loadingDetail')}</span>
                </div>
              ) : detail ? (
                detail.outcome === 'failed_blocked' || detail.outcome === 'failed_passed' ? (
                  <div className="space-y-2.5">
                    <div className="flex items-start gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3 py-2.5 text-[12px] leading-relaxed text-destructive-ink">
                      <ShieldAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                      <div className="space-y-1">
                        <p>{formatRewriteReason(detail.outcome, detail.reason, t)}</p>
                        {formatRewriteNextStep(detail.reason, t) && (
                          <p className="opacity-90">{formatRewriteNextStep(detail.reason, t)}</p>
                        )}
                      </div>
                    </div>
                    <SourceFilterDiffView
                      beforeText={detail.original_text}
                      afterText={null}
                      mode="before"
                      compact
                    />
                  </div>
                ) : (
                  <SourceFilterDiffView
                    beforeText={detail.original_text}
                    afterText={detail.rewritten_text}
                    mode="side_by_side"
                    compact
                  />
                )
              ) : null}
            </div>
          )}
        </div>
      )}
    </section>
  );
};
