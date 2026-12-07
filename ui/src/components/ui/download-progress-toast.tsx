import { CheckCircle, Download, RotateCcw, X, XCircle } from 'lucide-react';
import { useLayoutEffect, useRef, type MouseEvent, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import type { DownloadState, SavedAttachmentAction, SavedAttachmentActions } from '@/lib/attachmentDownload';
import { formatBytes } from '@/lib/filePreview';
import { isDesktopViewport } from '@/lib/useIsDesktop';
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
  completionActions,
  actionUnavailable,
  onCompletionAction,
  onCompletionInteraction,
}: {
  filename: string;
  state: DownloadState;
  onDismiss?: () => void;
  onAction?: () => void;
  hitRegion?: boolean;
  completionActions?: SavedAttachmentActions;
  actionUnavailable?: boolean;
  onCompletionAction?: (id: string) => boolean;
  onCompletionInteraction?: (id: string, paused: boolean) => void;
}) {
  const { t } = useTranslation();
  const failed = state.kind === 'failed';
  const Icon = failed ? XCircle : state.kind === 'saved' ? CheckCircle : Download;
  const downloaded = state.kind === 'downloading' ? formatBytes(state.received) : '';
  const total = state.kind === 'downloading' ? formatBytes(state.total) : '';
  const percent = state.kind === 'downloading' && state.received && state.total
    ? Math.floor(state.received * 100 / state.total) : null;
  const card = useRef<HTMLDivElement>(null);
  const interaction = useRef({ hovered: false, focused: false });
  const completionId = state.kind === 'saved' ? completionActions?.id : undefined;
  const actionable = completionId !== undefined;
  const location = state.kind === 'saved'
    ? state.inDownloads ? t('chat.media.progress.savedInDownloads')
      : state.directory ? t('chat.media.progress.savedInDirectory', { directory: state.directory })
        : state.location
    : undefined;
  // The anchor can unmount (including during a chat switch) while its owner
  // stays alive. Release its hover/focus hold even if no leave/blur fires.
  useLayoutEffect(() => {
    if (!completionId) return;
    // A pointer or keyboard focus can already be on the card when the bytes
    // finish; no new enter/focus event is guaranteed at that transition.
    const { hovered } = interaction.current;
    const focused = card.current?.contains(document.activeElement) ?? false;
    interaction.current.focused = focused;
    onCompletionInteraction?.(completionId, hovered || focused);
    return () => {
      interaction.current = { hovered: false, focused: false };
      onCompletionInteraction?.(completionId, false);
    };
  }, [completionId, onCompletionInteraction]);

  const interact = (key: 'hovered' | 'focused', active: boolean) => {
    interaction.current[key] = active;
    if (completionId) onCompletionInteraction?.(completionId, interaction.current.hovered || interaction.current.focused);
  };
  const actionLink = (action: SavedAttachmentAction) => `avibe-app://attachment-action/${action}/${completionActions?.id}`;
  const activate = (event: MouseEvent<HTMLAnchorElement>) => {
    if (!event.nativeEvent.isTrusted || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey
        || !completionId || !isDesktopViewport() || navigator.userActivation?.isActive === false
        || !onCompletionAction?.(completionId)) {
      event.preventDefault();
    }
  };

  return (
    <div
      ref={card}
      data-pet-hit={hitRegion || undefined}
      onPointerEnter={(event) => { if (event.pointerType !== 'touch') interact('hovered', true); }}
      onPointerLeave={() => interact('hovered', false)}
      onFocus={() => interact('focused', true)}
      onBlur={(event) => {
        if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) {
          interact('focused', false);
        }
      }}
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
            {location && (
              <div className={cn('mt-1.5 break-all text-xs text-muted', actionable && 'md:hidden')}>
                {location}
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

      {state.kind === 'saved' && completionActions && (
        <div className="ml-8 mt-0.5 -mb-1 hidden min-w-0 items-center gap-2 md:flex">
          <div className="min-w-0 flex-1 truncate text-xs text-muted" title={location}>
            {location}
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            <Button asChild variant="ghost" size="2xs">
              <a href={actionLink('reveal')} onClick={activate}>
                {t(completionActions.platform === 'macos' ? 'chat.media.progress.revealFinder' : 'chat.media.progress.revealFolder')}
              </a>
            </Button>
            {completionActions.open && (
              <Button asChild size="2xs">
                <a href={actionLink('open')} onClick={activate}>{t('chat.media.progress.open')}</a>
              </Button>
            )}
          </div>
        </div>
      )}
      {actionUnavailable && (
        <div role="status" className="mt-1.5 ml-8 text-xs text-muted">{t('chat.media.progress.actionUnavailable')}</div>
      )}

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
