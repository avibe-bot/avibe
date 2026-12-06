import { CheckCircle, Download, RotateCcw, X, XCircle } from 'lucide-react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import type { DownloadState } from '@/lib/attachmentDownload';
import { formatBytes } from '@/lib/filePreview';
import { cn } from '@/lib/utils';

export function DownloadToastStack({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn(
    'pointer-events-none absolute right-3 bottom-full left-3 z-[100] flex max-h-[55dvh] flex-col gap-2 overflow-y-auto p-1 md:right-3 md:left-auto md:w-98',
    className,
  )}>{children}</div>;
}

// ui/design: chat/download-progress/{known,unknown,saved,failed,phone-*}
export function DownloadProgressToast({
  filename,
  state,
  onDismiss,
  onAction,
  hitRegion,
}: {
  filename: string;
  state: DownloadState;
  onDismiss?: () => void;
  onAction?: () => void;
  hitRegion?: boolean;
}) {
  const { t } = useTranslation();
  const failed = state.kind === 'failed';
  const Icon = failed ? XCircle : state.kind === 'saved' ? CheckCircle : Download;
  const downloaded = state.kind === 'downloading' ? formatBytes(state.received) : '';
  const total = state.kind === 'downloading' ? formatBytes(state.total) : '';
  const percent = state.kind === 'downloading' && state.received && state.total
    ? Math.floor(state.received * 100 / state.total) : null;

  return (
    <div
      data-pet-hit={hitRegion || undefined}
      className={cn(
        'pointer-events-auto w-full shrink-0 rounded-lg border border-edge bg-popover px-4 py-3 shadow-elevation-2',
        failed
          ? 'bg-linear-to-r from-destructive/10 to-destructive/10'
          : 'bg-linear-to-r from-mint/10 to-mint/10',
      )}
    >
      <div className="flex items-start gap-3">
        <Icon
          aria-hidden="true"
          className={cn('mt-0.5 size-5 shrink-0', failed ? 'text-destructive-ink' : 'text-mint-ink')}
        />
        <div className="min-w-0 flex-1">
          <div role="status" aria-atomic="true">
            <div className={cn('text-sm font-semibold', failed ? 'text-destructive-ink' : 'text-foreground')}>
              {t(`chat.media.progress.${state.kind}`)}
            </div>
            <div className="mt-0.5 line-clamp-2 break-all text-xs font-medium text-foreground">{filename}</div>
            {state.kind === 'saved' && (state.inDownloads || state.location) && (
              <div className="mt-1.5 break-all text-xs text-muted">
                {state.inDownloads ? t('chat.media.progress.savedInDownloads') : state.location}
              </div>
            )}
            {state.kind === 'shareReady' && (
              <div className="mt-1.5 text-xs text-muted">{t('chat.media.progress.shareHint')}</div>
            )}
            {failed && (
              <div className="mt-1.5 text-xs text-destructive-ink">{t(`chat.media.progress.reason.${state.reason}`)}</div>
            )}
          </div>

          {percent !== null && (
            <>
              <div className="mt-2 flex items-center justify-between gap-3 text-xs text-muted">
                <span className="tabular-nums">{t('chat.media.progress.knownTotal', { downloaded, total })}</span>
                <span className="shrink-0 font-semibold tabular-nums text-mint-ink">{t('chat.media.progress.percent', { percent })}</span>
              </div>
              <div
                className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-mint/15"
                role="progressbar"
                aria-label={t('chat.media.progress.label')}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={percent}
              >
                <div
                  className="h-full origin-left rounded-full bg-mint"
                  style={{ transform: `scaleX(${percent / 100})` }}
                />
              </div>
            </>
          )}

          {downloaded && percent === null && (
            <div className="mt-2 text-xs text-muted">
              <span className="tabular-nums">{t('chat.media.progress.unknownTotal', { downloaded })}</span>
            </div>
          )}
        </div>

        <Button
          variant="ghost"
          size="icon"
          className="size-11 shrink-0 text-muted md:size-8"
          aria-label={t('chat.viewer.close')}
          onClick={onDismiss}
        >
          <X className="size-4" />
        </Button>
      </div>

      {(failed || state.kind === 'shareReady') && (
        <div className="-mx-4 -mb-3 mt-3 px-3 py-2 md:mx-0 md:mb-0 md:mt-2 md:flex md:justify-end md:p-0">
          <Button
            variant="ghost"
            size="sm"
            className={cn('h-11 w-full justify-center gap-1.5 md:h-8 md:w-auto', failed ? 'text-destructive-ink' : 'text-mint-ink')}
            onClick={onAction}
          >
            {failed && <RotateCcw className="size-3.5" />}
            {t(failed ? 'chat.media.progress.retry' : 'chat.media.progress.shareAction')}
          </Button>
        </div>
      )}
    </div>
  );
}
