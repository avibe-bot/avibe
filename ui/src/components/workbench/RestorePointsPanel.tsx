// Vibey session Restore Points surface (ui/design: chat/restore-points/desktop-points-panel,
// phone-points-list, desktop-bot-points, phone-bot-points, desktop-point-busy, phone-point-busy).
// Desktop renders as a docked right-hand panel beside the live ChatPage; phone renders as a
// full-screen view with Back. Lists load lazily only while mounted (open), never returning bodies.
// "Return here" is dormant until the server reports return_available: true (B2/B3).
import React, { useCallback, useEffect, useState } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  Bot,
  Check,
  CheckCircle2,
  ChevronLeft,
  History,
  Loader2,
  RefreshCw,
  RotateCcw,
  TriangleAlert,
  X,
} from 'lucide-react';

import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../ui/dialog';
import { Input } from '../ui/input';
import {
  RESTORE_POINT_LABEL_MAX_LENGTH,
  restorePointsApi,
  RestorePointsApiError,
  validateRestorePointLabel,
  type RestorePointEntry,
  type RestorePointsListResponse,
  type RestorePointReturnResult,
} from './restorePointsApi';
import {
  formatRestorePointLabel,
  formatRestorePointTime,
  formatRestorePointTokens,
  mapRestorePointError,
} from './restorePointsFormat';
import { RestorePointReturnConfirm } from './RestorePointReturnConfirm';

export interface RestorePointsPanelProps {
  variant: 'desktop' | 'phone';
  sessionId: string;
  sessionTitle: string;
  isBot?: boolean;
  running?: boolean;
  /** From bootstrap/settings status; combined with list response return_available (default false). */
  returnAvailable?: boolean;
  onClose: () => void;
  onReturned?: (result: RestorePointReturnResult, targetLabel: string, savedLabel: string | null) => void;
}

const MetaDot: React.FC = () => (
  <span className="size-1 shrink-0 rounded-full bg-border-strong" aria-hidden="true" />
);

type ListLoadState = {
  sessionId: string;
  epoch: number;
  data: RestorePointsListResponse | null;
  errorCode: string | null;
};

export const RestorePointsPanel: React.FC<RestorePointsPanelProps> = ({
  variant,
  sessionId,
  sessionTitle,
  isBot = false,
  running = false,
  returnAvailable = false,
  onClose,
  onReturned,
}) => {
  const { t, i18n } = useTranslation();
  const [reloadEpoch, setReloadEpoch] = useState(0);
  const [loadState, setLoadState] = useState<ListLoadState | null>(null);
  const [creating, setCreating] = useState(false);
  const [actionErrorCode, setActionErrorCode] = useState<string | null>(null);

  // Inline rename state
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [renameSaving, setRenameSaving] = useState(false);
  const [renameErrorCode, setRenameErrorCode] = useState<string | null>(null);

  // Delete confirm dialog state
  const [deleteTarget, setDeleteTarget] = useState<RestorePointEntry | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteErrorCode, setDeleteErrorCode] = useState<string | null>(null);

  // Dormant return confirm state (reachable only when effectiveReturnAvailable === true)
  const [returnTarget, setReturnTarget] = useState<RestorePointEntry | null>(null);

  // Reset per-session transient states when switching sessions, and reload when a running Turn settles.
  const [prevSessionId, setPrevSessionId] = useState(sessionId);
  const [prevRunning, setPrevRunning] = useState(running);
  if (prevSessionId !== sessionId) {
    setPrevSessionId(sessionId);
    setPrevRunning(running);
    setActionErrorCode(null);
    setRenamingId(null);
    setRenameDraft('');
    setRenameErrorCode(null);
    setDeleteTarget(null);
    setDeleteErrorCode(null);
    setReturnTarget(null);
  } else if (prevRunning !== running) {
    setPrevRunning(running);
    if (prevRunning && !running) {
      setReloadEpoch((prev) => prev + 1);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void restorePointsApi
      .list(sessionId, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setLoadState({ sessionId, epoch: reloadEpoch, data, errorCode: null });
        }
      })
      .catch((cause) => {
        if (!controller.signal.aborted) {
          const code = cause instanceof RestorePointsApiError ? cause.code : 'unavailable';
          setLoadState({ sessionId, epoch: reloadEpoch, data: null, errorCode: code });
        }
      });
    return () => controller.abort();
  }, [sessionId, reloadEpoch]);

  const currentForSession = loadState?.sessionId === sessionId ? loadState : null;
  const listData = currentForSession?.data ?? null;
  const listErrorCode = currentForSession?.errorCode ?? null;
  const loading = !currentForSession || (currentForSession.epoch !== reloadEpoch && !listData);
  const points = listData?.points ?? [];
  const effectiveReturnAvailable = Boolean(returnAvailable || listData?.return_available);
  const isBusy = Boolean(running || listData?.busy_reason === 'busy');

  const triggerReload = useCallback(() => {
    setActionErrorCode(null);
    setReloadEpoch((prev) => prev + 1);
  }, []);

  const handleSaveNow = async () => {
    if (creating || isBusy) return;
    setCreating(true);
    setActionErrorCode(null);
    try {
      await restorePointsApi.create(sessionId);
      setReloadEpoch((prev) => prev + 1);
    } catch (cause) {
      setActionErrorCode(cause instanceof RestorePointsApiError ? cause.code : 'unavailable');
    } finally {
      setCreating(false);
    }
  };

  const startRename = (point: RestorePointEntry) => {
    setRenamingId(point.id);
    setRenameDraft(formatRestorePointLabel(point, i18n.language, t));
    setRenameErrorCode(null);
    setActionErrorCode(null);
  };

  const cancelRename = () => {
    setRenamingId(null);
    setRenameDraft('');
    setRenameErrorCode(null);
  };

  const commitRename = async (pointId: string) => {
    if (renameSaving) return;
    const valid = validateRestorePointLabel(renameDraft);
    if (!valid) {
      setRenameErrorCode('invalid_payload');
      return;
    }
    setRenameSaving(true);
    setRenameErrorCode(null);
    try {
      await restorePointsApi.rename(sessionId, pointId, valid);
      setRenamingId(null);
      setRenameDraft('');
      setReloadEpoch((prev) => prev + 1);
    } catch (cause) {
      setRenameErrorCode(cause instanceof RestorePointsApiError ? cause.code : 'unavailable');
    } finally {
      setRenameSaving(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    setDeleteErrorCode(null);
    try {
      await restorePointsApi.remove(sessionId, deleteTarget.id);
      if (renamingId === deleteTarget.id) cancelRename();
      setDeleteTarget(null);
      setReloadEpoch((prev) => prev + 1);
    } catch (cause) {
      setDeleteErrorCode(cause instanceof RestorePointsApiError ? cause.code : 'unavailable');
    } finally {
      setDeleting(false);
    }
  };

  const handleReturned = (result: RestorePointReturnResult, targetLabel: string) => {
    setLoadState({
      sessionId,
      epoch: reloadEpoch,
      data: {
        points: result.points,
        present_is_point: result.present_is_point,
        busy_reason: result.busy_reason,
        return_available: effectiveReturnAvailable,
      },
      errorCode: null,
    });
    const savedPoint = result.saved_point_id
      ? result.points.find((item) => item.id === result.saved_point_id) ?? null
      : null;
    const savedLabel = savedPoint ? formatRestorePointLabel(savedPoint, i18n.language, t) : null;
    onReturned?.(result, targetLabel, savedLabel);
  };

  const isPhone = variant === 'phone';
  const bodyContent = (
    <>
      {/* Always-visible one-line scope note */}
      <p
        className={clsx(
          'border border-edge bg-surface text-xs leading-relaxed text-muted shadow-elevation-0',
          isPhone ? 'rounded-xl px-3.5 py-3' : 'rounded-lg px-3 py-2.5',
        )}
      >
        {t('chat.restorePoints.scopeNote')}
      </p>

      {/* Running / busy banner */}
      {isBusy && (
        <div
          role="alert"
          className={clsx(
            'flex items-start justify-between border border-gold/40 bg-gold/10 text-xs text-gold-ink',
            isPhone ? 'gap-2.5 rounded-xl px-3.5 py-3 leading-relaxed' : 'gap-2 rounded-lg px-3 py-2.5 leading-snug',
          )}
        >
          <div className="flex items-start gap-2">
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>
              {t(
                effectiveReturnAvailable
                  ? 'chat.restorePoints.runningBanner'
                  : 'chat.restorePoints.runningBannerManageOnly',
              )}
            </span>
          </div>
          {!running && listData?.busy_reason === 'busy' && (
            <Button
              type="button"
              variant="outline"
              size="xs"
              onClick={triggerReload}
              className="shrink-0"
            >
              <RefreshCw className="size-3" aria-hidden="true" />
              <span>{t('chat.restorePoints.refresh')}</span>
            </Button>
          )}
        </div>
      )}

      {/* Primary create action */}
      <Button
        type="button"
        variant="brand"
        disabled={isBusy || creating || listErrorCode === 'feature_off' || listErrorCode === 'archived'}
        data-testid="restore-points-create"
        onClick={() => void handleSaveNow()}
        className={clsx('w-full text-sm', isPhone ? 'min-h-12' : 'h-10')}
      >
        {creating ? (
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        ) : (
          <History className={isPhone ? 'size-4' : 'size-3.5'} aria-hidden="true" />
        )}
        <span>{creating ? t('chat.restorePoints.saving') : t('chat.restorePoints.saveNow')}</span>
      </Button>

      {/* Action error banner (create / stale_head / limit / etc.) */}
      {actionErrorCode && (
        <div
          role="alert"
          className="flex items-start justify-between gap-2 rounded-xl border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-xs leading-relaxed text-destructive-ink"
        >
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{mapRestorePointError(actionErrorCode, t)}</span>
          </div>
          {actionErrorCode === 'stale_head' && (
            <Button
              type="button"
              variant="outline"
              size="xs"
              onClick={triggerReload}
              className="shrink-0"
            >
              <RefreshCw className="size-3" aria-hidden="true" />
              <span>{t('chat.restorePoints.refresh')}</span>
            </Button>
          )}
        </div>
      )}

      {/* List state: loading / error / empty / rows */}
      {loading && points.length === 0 ? (
        <div className="flex items-center justify-center gap-2 rounded-xl border border-border bg-surface py-8 text-xs text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('chat.restorePoints.loading')}</span>
        </div>
      ) : listErrorCode && points.length === 0 ? (
        <div
          role="alert"
          className="flex flex-col items-start gap-2.5 rounded-xl border border-destructive/40 bg-destructive/10 px-3.5 py-3 text-xs leading-relaxed text-destructive-ink"
        >
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{mapRestorePointError(listErrorCode, t)}</span>
          </div>
          <Button type="button" variant="outline" size="xs" onClick={triggerReload}>
            <RefreshCw className="size-3" aria-hidden="true" />
            <span>{t('chat.restorePoints.retry')}</span>
          </Button>
        </div>
      ) : points.length === 0 ? (
        <p className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-xs leading-relaxed text-muted">
          {t('chat.restorePoints.empty')}
        </p>
      ) : (
        <div className="flex flex-col gap-2.5">
          {points.map((point) => {
            const hasCustomLabel = Boolean(point.label && point.label.trim());
            const label = formatRestorePointLabel(point, i18n.language, t);
            const timeText = formatRestorePointTime(point.created_at, i18n.language, t);
            const tokensText = formatRestorePointTokens(point.tokens, i18n.language, t);
            const isManual = point.kind === 'manual';
            const isRenaming = renamingId === point.id;
            const showReturnButton = effectiveReturnAvailable && !point.current;

            return (
              <section
                key={point.id}
                data-restore-point-id={point.id}
                className={clsx(
                  'flex flex-col rounded-xl border bg-surface shadow-elevation-0',
                  isPhone ? 'gap-2.5 p-3.5' : 'gap-2 p-3',
                  point.current ? 'border-mint/40' : 'border-edge',
                )}
              >
                {isRenaming ? (
                  <form
                    className="flex flex-col gap-2"
                    onSubmit={(event) => {
                      event.preventDefault();
                      void commitRename(point.id);
                    }}
                  >
                    <Input
                      value={renameDraft}
                      maxLength={RESTORE_POINT_LABEL_MAX_LENGTH}
                      disabled={renameSaving}
                      aria-label={t('chat.restorePoints.renameLabel')}
                      placeholder={t('chat.restorePoints.renamePlaceholder')}
                      onChange={(event) => {
                        setRenameDraft(event.target.value);
                        if (renameErrorCode) setRenameErrorCode(null);
                      }}
                      onKeyDown={(event) => {
                        if (event.key === 'Escape') {
                          event.preventDefault();
                          cancelRename();
                        }
                      }}
                      className="h-9 text-xs"
                    />
                    {renameErrorCode && (
                      <p role="alert" className="text-xs text-destructive-ink">
                        {mapRestorePointError(renameErrorCode, t)}
                      </p>
                    )}
                    <div className="flex items-center justify-end gap-1.5">
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        disabled={renameSaving}
                        onClick={cancelRename}
                      >
                        {t('common.cancel')}
                      </Button>
                      <Button type="submit" variant="brand" size="xs" disabled={renameSaving}>
                        {renameSaving ? (
                          <Loader2 className="size-3 animate-spin" aria-hidden="true" />
                        ) : (
                          <Check className="size-3" aria-hidden="true" />
                        )}
                        <span>{t('common.save')}</span>
                      </Button>
                    </div>
                  </form>
                ) : (
                  <>
                    <div className={clsx('flex flex-col', isPhone ? 'gap-1' : 'gap-0.5')}>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="min-w-0 break-words text-sm font-semibold text-foreground">
                          {label}
                        </span>
                        <Badge
                          variant={isManual ? 'info' : 'secondary'}
                          title={isManual ? undefined : t('chat.restorePoints.kindAutoTooltip')}
                          className={isPhone ? 'px-2 py-0 text-2xs' : 'px-1.5 py-0 text-2xs'}
                        >
                          {t(isManual ? 'chat.restorePoints.kindManual' : 'chat.restorePoints.kindAuto')}
                        </Badge>
                        {point.current && (
                          <Badge
                            variant="success"
                            className={isPhone ? 'px-2 py-0 text-2xs' : 'px-1.5 py-0 text-2xs'}
                          >
                            <CheckCircle2 className={isPhone ? 'size-3' : 'size-2.5'} aria-hidden="true" />
                            <span>{t('chat.restorePoints.current')}</span>
                          </Badge>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs tabular-nums text-muted">
                        {hasCustomLabel && (
                          <>
                            <span>{timeText}</span>
                            <MetaDot />
                          </>
                        )}
                        <span>{tokensText}</span>
                      </div>
                    </div>

                    <div
                      className={clsx(
                        'flex flex-wrap items-center border-t border-border',
                        isPhone ? 'gap-2 pt-2.5' : 'gap-1.5 pt-2',
                        !showReturnButton && 'justify-end',
                      )}
                    >
                      {showReturnButton && (
                        <Button
                          type="button"
                          variant="outline"
                          size={isPhone ? 'default' : 'xs'}
                          disabled={isBusy}
                          data-testid={`restore-point-return-${point.id}`}
                          onClick={() => setReturnTarget(point)}
                          className={isPhone ? 'min-h-11 flex-1 px-3 text-sm' : 'flex-1 text-xs'}
                        >
                          <RotateCcw className={isPhone ? 'size-3.5' : 'size-3'} aria-hidden="true" />
                          <span>{t('chat.restorePoints.returnHere')}</span>
                        </Button>
                      )}
                      <Button
                        type="button"
                        variant="ghost"
                        size={isPhone ? 'default' : 'xs'}
                        onClick={() => startRename(point)}
                        className={
                          isPhone
                            ? 'min-h-11 px-3 text-sm text-muted hover:text-foreground'
                            : 'px-2.5 text-xs text-muted hover:text-foreground'
                        }
                      >
                        {t('chat.restorePoints.rename')}
                      </Button>
                      <Button
                        type="button"
                        variant="destructive-soft"
                        size={isPhone ? 'default' : 'xs'}
                        onClick={() => {
                          setDeleteErrorCode(null);
                          setDeleteTarget(point);
                        }}
                        className={isPhone ? 'min-h-11 px-3 text-sm' : 'px-2.5 text-xs'}
                      >
                        {t('chat.restorePoints.delete')}
                      </Button>
                    </div>
                  </>
                )}
              </section>
            );
          })}
        </div>
      )}
    </>
  );

  const deleteTargetName = deleteTarget
    ? formatRestorePointLabel(deleteTarget, i18n.language, t)
    : '';

  const dialogs = (
    <>
      <Dialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (deleting) return;
          if (!open) {
            setDeleteTarget(null);
            setDeleteErrorCode(null);
          }
        }}
      >
        <DialogContent className="max-w-sm" closeLabel={t('common.close')}>
          <DialogHeader>
            <DialogTitle>{t('chat.restorePoints.deleteConfirmTitle', { name: deleteTargetName })}</DialogTitle>
            <DialogDescription>{t('chat.restorePoints.deleteConfirmBody')}</DialogDescription>
          </DialogHeader>
          {deleteErrorCode && (
            <p role="alert" className="text-xs text-destructive-ink">
              {mapRestorePointError(deleteErrorCode, t)}
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={deleting}
              onClick={() => {
                setDeleteTarget(null);
                setDeleteErrorCode(null);
              }}
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={deleting}
              onClick={() => void handleConfirmDelete()}
            >
              {deleting ? t('chat.restorePoints.deleting') : t('chat.restorePoints.deleteConfirmAction')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {effectiveReturnAvailable && (
        <RestorePointReturnConfirm
          open={Boolean(returnTarget)}
          variant={variant}
          sessionId={sessionId}
          point={returnTarget}
          onOpenChange={(open) => {
            if (!open) setReturnTarget(null);
          }}
          onReturned={handleReturned}
        />
      )}
    </>
  );

  if (isPhone) {
    return (
      <div
        data-testid="restore-points-phone-page"
        className="absolute inset-0 z-30 flex min-h-full flex-col overflow-y-auto bg-background"
      >
        <header className="sticky top-0 z-20 flex min-h-14 shrink-0 items-center gap-2 border-b border-border bg-surface px-2.5 pb-2 pt-2">
          <button
            type="button"
            aria-label={t('chat.back')}
            onClick={onClose}
            className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
          >
            <ChevronLeft className="size-5" aria-hidden="true" />
          </button>
          <div className="flex min-w-0 flex-1 flex-col">
            <div className="flex items-center gap-1.5">
              <h1 className="truncate text-base font-bold leading-tight text-foreground">
                {t('chat.restorePoints.title')}
              </h1>
              <MetaDot />
              <span className="truncate text-sm font-medium text-foreground">{sessionTitle}</span>
              {isBot && (
                <Badge variant="info" className="shrink-0 px-1.5 py-0 text-2xs">
                  <Bot className="size-2.5" aria-hidden="true" />
                  <span>{t('chat.restorePoints.botBadge')}</span>
                </Badge>
              )}
            </div>
            <span className="text-xs text-muted">{t('chat.restorePoints.experimental')}</span>
          </div>
        </header>

        <main className="flex flex-1 flex-col gap-3.5 px-3.5 pb-6 pt-3">
          {bodyContent}
          <p className="px-1 text-xs leading-relaxed text-muted">
            {t('chat.restorePoints.footerLimit')}
          </p>
        </main>
        {dialogs}
      </div>
    );
  }

  return (
    <aside
      data-testid="restore-points-desktop-panel"
      aria-label={t('chat.restorePoints.title')}
      className="flex w-96 shrink-0 flex-col overflow-hidden border-l border-border bg-surface/95"
    >
      <div className="flex shrink-0 items-center justify-between border-b border-border bg-surface px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 className="text-sm font-bold text-foreground">{t('chat.restorePoints.title')}</h2>
          <span className="text-xs text-muted">{t('chat.restorePoints.experimental')}</span>
        </div>
        <button
          type="button"
          aria-label={t('chat.restorePoints.closePanel')}
          onClick={onClose}
          className="grid size-8 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
        >
          <X className="size-4" aria-hidden="true" />
        </button>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
        {bodyContent}
      </div>

      <div className="shrink-0 border-t border-border bg-surface/70 px-4 py-2.5 text-xs leading-relaxed text-muted">
        {t('chat.restorePoints.footerLimit')}
      </div>
      {dialogs}
    </aside>
  );
};
