// Vibey session Restore Points surface (ui/design: chat/restore-points/*).
// Timeline redesign matching chat/restore-points-redraw/*:
// - Desktop: docked right-hand w-96 panel beside ChatPage; header carries mint icon tile,
//   20-per-session rule behind InfoHint (ⓘ), Save-now CTA, and Close; timeline rows reveal
//   quiet rename/delete icons (and dormant "Return here" when return_available) on hover or selection.
// - Phone: full-screen page with Back, title + ⓘ + session subtitle + Save-now CTA,
//   glass-card timeline where tapping a row selects it (showing "Return here" when available)
//   and ⋯ opens a bottom-sheet menu for Rename / Delete.
// Lists load lazily only while mounted (open), never returning bodies.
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
  MoreHorizontal,
  Pencil,
  RefreshCw,
  RotateCcw,
  Trash2,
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
import { InfoHint } from '../ui/info-hint';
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
  formatRestorePointRowName,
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
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // Phone row ⋯ bottom-sheet menu target
  const [menuPoint, setMenuPoint] = useState<RestorePointEntry | null>(null);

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
    setSelectedId(null);
    setMenuPoint(null);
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
  const saveDisabled =
    isBusy || creating || listErrorCode === 'feature_off' || listErrorCode === 'archived';

  const triggerReload = useCallback(() => {
    setActionErrorCode(null);
    setReloadEpoch((prev) => prev + 1);
  }, []);

  const handleSaveNow = async () => {
    if (saveDisabled) return;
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
    setMenuPoint(null);
    setSelectedId(point.id);
    setRenamingId(point.id);
    setRenameDraft(formatRestorePointRowName(point, i18n.language, t));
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
      if (selectedId === deleteTarget.id) setSelectedId(null);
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
    setSelectedId(null);
    const savedPoint = result.saved_point_id
      ? result.points.find((item) => item.id === result.saved_point_id) ?? null
      : null;
    const savedLabel = savedPoint ? formatRestorePointLabel(savedPoint, i18n.language, t) : null;
    onReturned?.(result, targetLabel, savedLabel);
  };

  const isPhone = variant === 'phone';

  const statusBanners = (
    <>
      {isBusy && (
        <div
          role="alert"
          className={clsx(
            'flex items-start justify-between border border-gold/40 bg-gold/10 text-xs text-gold-ink',
            isPhone
              ? 'gap-2.5 rounded-xl px-3.5 py-2.5 leading-relaxed'
              : 'mx-3 mt-2 gap-2 rounded-lg px-3 py-2 leading-snug',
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

      {actionErrorCode && (
        <div
          role="alert"
          className={clsx(
            'flex items-start justify-between gap-2 border border-destructive/40 bg-destructive/10 text-xs leading-relaxed text-destructive-ink',
            isPhone ? 'rounded-xl px-3.5 py-2.5' : 'mx-3 mt-2 rounded-lg px-3 py-2',
          )}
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
    </>
  );

  const listContent = loading && points.length === 0 ? (
    <div className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
      <Loader2 className="size-4 animate-spin" aria-hidden="true" />
      <span>{t('chat.restorePoints.loading')}</span>
    </div>
  ) : listErrorCode && points.length === 0 ? (
    <div
      role="alert"
      className={clsx(
        'flex flex-col items-start gap-2.5 rounded-xl border border-destructive/40 bg-destructive/10 px-3.5 py-3 text-xs leading-relaxed text-destructive-ink',
        !isPhone && 'mx-1.5',
      )}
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
    <p
      className={clsx(
        'rounded-xl border border-dashed border-border bg-surface/60 px-4 py-8 text-center text-xs leading-relaxed text-muted',
        !isPhone && 'mx-1.5',
      )}
    >
      {t('chat.restorePoints.empty')}
    </p>
  ) : (
    <ol className="flex flex-col">
      {points.map((point, idx) => {
        const hasCustomLabel = Boolean(point.label && point.label.trim());
        const rowName = formatRestorePointRowName(point, i18n.language, t);
        const timeText = formatRestorePointTime(point.created_at, i18n.language, t);
        const tokensText = formatRestorePointTokens(point.tokens, i18n.language, t);
        const isManual = point.kind === 'manual';
        const isRenaming = renamingId === point.id;
        const isSelected = selectedId === point.id;
        const showReturn = effectiveReturnAvailable && !point.current;
        const isLast = idx === points.length - 1;

        const rowSurfaceBg = isSelected
          ? 'bg-surface-mint-strong'
          : point.current
            ? 'bg-surface-mint'
            : 'bg-surface-wash';
        const rowSurfaceFadeTo = isSelected
          ? 'to-surface-mint-strong'
          : point.current
            ? 'to-surface-mint'
            : 'to-surface-wash';

        return (
          <li
            key={point.id}
            data-rp-row={point.id}
            data-restore-point-id={point.id}
            className={clsx(
              'group relative flex items-center gap-3 rounded-lg pr-2 transition-colors',
              isPhone ? 'min-h-14 pl-2' : 'min-h-12 pl-1.5',
              isSelected || point.current
                ? rowSurfaceBg
                : 'hover:bg-surface-wash focus-within:bg-surface-wash',
            )}
          >
            {/* Timeline gutter */}
            <span
              aria-hidden="true"
              className="relative flex w-4 shrink-0 justify-center self-stretch"
            >
              {!isLast && <span className="absolute bottom-0 top-1/2 w-px bg-border" />}
              <span className="absolute bottom-1/2 top-0 w-px bg-border group-first:hidden" />
              <span
                className={clsx(
                  'relative z-10 my-auto rounded-full',
                  point.current
                    ? 'size-2.5 bg-mint shadow-glow-dot-mint'
                    : isManual
                      ? 'size-2 border-2 border-cyan bg-surface'
                      : 'size-2 border-2 border-border-strong bg-surface',
                )}
              />
            </span>

            {isRenaming ? (
              <form
                className="flex min-w-0 flex-1 flex-col gap-2 py-2"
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
                  className="h-8 text-xs"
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
                <button
                  type="button"
                  data-rp-row-select={point.id}
                  onClick={() => setSelectedId((prev) => (prev === point.id ? null : point.id))}
                  className="@container flex min-w-0 flex-1 flex-col gap-0.5 py-1.5 text-left"
                >
                  <span className="flex w-full min-w-0 items-center gap-1.5">
                    <span
                      title={rowName}
                      className="truncate text-sm font-semibold text-foreground"
                    >
                      {rowName}
                    </span>
                    {hasCustomLabel && (
                      <Badge
                        variant={isManual ? 'info' : 'secondary'}
                        title={isManual ? undefined : t('chat.restorePoints.kindAutoTooltip')}
                        className="shrink-0 px-1.5 py-0 text-2xs"
                      >
                        {t(isManual ? 'chat.restorePoints.kindManual' : 'chat.restorePoints.kindAuto')}
                      </Badge>
                    )}
                    {point.current && (
                      <Badge variant="success" className="shrink-0 px-1.5 py-0 text-2xs">
                        <CheckCircle2 className="size-2.5" aria-hidden="true" />
                        <span>{t('chat.restorePoints.current')}</span>
                      </Badge>
                    )}
                  </span>
                  <span
                    data-rp-row-meta={point.id}
                    className="flex w-full min-w-0 items-center gap-1.5 overflow-hidden whitespace-nowrap text-xs tabular-nums text-muted"
                  >
                    <span className="min-w-0 truncate whitespace-nowrap">{timeText}</span>
                    <span className="hidden shrink-0 items-center gap-1.5 whitespace-nowrap @[12.5rem]:inline-flex">
                      <MetaDot />
                      <span>{tokensText}</span>
                    </span>
                  </span>
                </button>

                {isPhone ? (
                  <span className="flex shrink-0 items-center gap-1">
                    {isSelected && showReturn && (
                      <Button
                        type="button"
                        variant="default"
                        size="sm"
                        disabled={isBusy}
                        data-testid={`restore-point-return-${point.id}`}
                        className="h-9 px-3"
                        onClick={() => setReturnTarget(point)}
                      >
                        <RotateCcw className="size-3.5" aria-hidden="true" />
                        <span>{t('chat.restorePoints.returnHere')}</span>
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      data-rp-row-menu={point.id}
                      aria-label={t('chat.restorePoints.moreActions')}
                      className="size-10 text-muted"
                      onClick={() => {
                        setSelectedId(point.id);
                        setMenuPoint(point);
                      }}
                    >
                      <MoreHorizontal className="size-4.5" aria-hidden="true" />
                    </Button>
                  </span>
                ) : (
                  <span
                    data-rp-row-actions={point.id}
                    className={clsx(
                      'pointer-events-none absolute inset-y-0 right-0 z-10 flex items-center rounded-r-lg transition-opacity',
                      isSelected
                        ? 'opacity-100'
                        : 'opacity-0 focus-within:opacity-100 group-hover:opacity-100',
                    )}
                  >
                    <span
                      aria-hidden="true"
                      className={clsx('h-full w-7 shrink-0 bg-gradient-to-r from-transparent', rowSurfaceFadeTo)}
                    />
                    <span
                      className={clsx(
                        'flex h-full items-center gap-0.5 rounded-r-lg pr-1.5',
                        rowSurfaceBg,
                        isSelected
                          ? 'pointer-events-auto'
                          : 'pointer-events-none focus-within:pointer-events-auto group-hover:pointer-events-auto',
                      )}
                    >
                      {showReturn && (
                        <Button
                          type="button"
                          variant="text"
                          size="xs"
                          disabled={isBusy}
                          data-testid={`restore-point-return-${point.id}`}
                          className="mr-1 h-7 border border-mint/40 bg-mint-soft/60 px-2.5"
                          onClick={() => {
                            setSelectedId(point.id);
                            setReturnTarget(point);
                          }}
                        >
                          <RotateCcw className="size-3" aria-hidden="true" />
                          <span>{t('chat.restorePoints.returnHere')}</span>
                        </Button>
                      )}
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        aria-label={t('chat.restorePoints.rename')}
                        title={t('chat.restorePoints.rename')}
                        className="size-7 text-muted hover:text-foreground"
                        onClick={() => startRename(point)}
                      >
                        <Pencil className="size-3.5" aria-hidden="true" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        aria-label={t('chat.restorePoints.delete')}
                        title={t('chat.restorePoints.delete')}
                        className="size-7 text-muted hover:bg-destructive/10 hover:text-destructive-ink"
                        onClick={() => {
                          setSelectedId(point.id);
                          setDeleteErrorCode(null);
                          setDeleteTarget(point);
                        }}
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </Button>
                    </span>
                  </span>
                )}
              </>
            )}
          </li>
        );
      })}
    </ol>
  );

  const deleteTargetName = deleteTarget
    ? formatRestorePointLabel(deleteTarget, i18n.language, t)
    : '';
  const menuPointName = menuPoint
    ? formatRestorePointRowName(menuPoint, i18n.language, t)
    : '';
  const menuPointTime = menuPoint
    ? formatRestorePointTime(menuPoint.created_at, i18n.language, t)
    : '';

  const dialogs = (
    <>
      {/* Phone ⋯ row actions bottom sheet */}
      <Dialog
        open={Boolean(menuPoint)}
        onOpenChange={(open) => {
          if (!open) setMenuPoint(null);
        }}
      >
        <DialogContent
          mobileSheetHeight="content"
          closeLabel={t('common.close')}
          className="content-start gap-3"
        >
          <DialogHeader className="text-left">
            <DialogTitle asChild>
              <div className="flex flex-wrap items-center gap-2 pr-8 text-sm">
                <span className="truncate font-semibold text-foreground">{menuPointName}</span>
                {menuPointTime && (
                  <span className="text-xs font-normal tabular-nums text-muted">
                    {menuPointTime}
                  </span>
                )}
              </div>
            </DialogTitle>
          </DialogHeader>
          {menuPoint && (
            <div className="flex flex-col overflow-hidden rounded-xl border border-edge bg-surface">
              <button
                type="button"
                onClick={() => startRename(menuPoint)}
                className="flex min-h-12 items-center gap-3 border-b border-border px-4 text-left text-sm text-foreground active:bg-surface-wash"
              >
                <Pencil className="size-4 text-muted" aria-hidden="true" />
                <span>{t('chat.restorePoints.rename')}</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  const target = menuPoint;
                  setMenuPoint(null);
                  setDeleteErrorCode(null);
                  setDeleteTarget(target);
                }}
                className="flex min-h-12 items-center gap-3 px-4 text-left text-sm text-destructive-ink active:bg-surface-wash"
              >
                <Trash2 className="size-4" aria-hidden="true" />
                <span>{t('chat.restorePoints.delete')}</span>
              </button>
            </div>
          )}
        </DialogContent>
      </Dialog>

      {/* Delete confirmation dialog */}
      <Dialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (deleting && !open) return;
          if (!open) {
            setDeleteTarget(null);
            setDeleteErrorCode(null);
          }
        }}
      >
        <DialogContent
          className="max-w-sm"
          mobileSheetHeight="content"
          closeLabel={t('common.close')}
          onEscapeKeyDown={(event) => {
            if (deleting) event.preventDefault();
          }}
          onPointerDownOutside={(event) => {
            if (deleting) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (deleting) event.preventDefault();
          }}
        >
          <DialogHeader className="text-left">
            <DialogTitle>{t('chat.restorePoints.deleteConfirmTitle', { name: deleteTargetName })}</DialogTitle>
            <DialogDescription>{t('chat.restorePoints.deleteConfirmBody')}</DialogDescription>
          </DialogHeader>
          {deleteErrorCode && (
            <p role="alert" className="text-xs text-destructive-ink">
              {mapRestorePointError(deleteErrorCode, t)}
            </p>
          )}
          <DialogFooter className="flex-row gap-2.5 sm:justify-end">
            <Button
              type="button"
              variant="outline"
              disabled={deleting}
              className="h-11 flex-1 sm:h-9 sm:flex-none"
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
              className="h-11 flex-1 sm:h-9 sm:flex-none"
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
          name={sessionTitle}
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
        className="page-glow-settings absolute inset-0 z-30 flex flex-col overflow-hidden"
      >
        <header className="flex min-h-14 shrink-0 items-center gap-1.5 border-b border-border bg-surface/90 px-2 pb-2 pt-[calc(0.5rem+env(safe-area-inset-top))] backdrop-blur-xl">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={t('chat.back')}
            className="size-11 shrink-0 text-muted"
            onClick={onClose}
          >
            <ChevronLeft className="size-5" aria-hidden="true" />
          </Button>
          <span className="flex min-w-0 flex-1 flex-col">
            <span className="flex min-w-0 items-center gap-1.5">
              <h1 className="shrink-0 text-base font-bold leading-tight text-foreground">
                {t('chat.restorePoints.title')}
              </h1>
              <InfoHint
                content={t('chat.restorePoints.footerLimit')}
                label={t('chat.restorePoints.footerLimit')}
              />
            </span>
            <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted">
              <span className="truncate">{sessionTitle}</span>
              {isBot && (
                <Badge variant="info" className="shrink-0 px-1.5 py-0 text-2xs">
                  <Bot className="size-2.5" aria-hidden="true" />
                  <span>{t('chat.restorePoints.botBadge')}</span>
                </Badge>
              )}
              <MetaDot />
              <span className="shrink-0">{t('chat.restorePoints.experimental')}</span>
            </span>
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={saveDisabled}
            data-testid="restore-points-create"
            onClick={() => void handleSaveNow()}
            className="mr-1 h-9 shrink-0 px-3"
          >
            {creating ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <History className="size-3.5" aria-hidden="true" />
            )}
            <span>{creating ? t('chat.restorePoints.saving') : t('chat.restorePoints.saveNow')}</span>
          </Button>
        </header>

        <main className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto px-3 pb-[calc(1.5rem+env(safe-area-inset-bottom))] pt-3">
          <p className="px-1.5 text-xs leading-relaxed text-muted">
            {t('chat.restorePoints.scopeNote')}
          </p>
          {statusBanners}
          {points.length > 0 ? (
            <div className="rounded-xl border border-edge bg-surface/80 p-1.5 shadow-elevation-1 backdrop-blur-xl">
              {listContent}
            </div>
          ) : (
            listContent
          )}
        </main>
        {dialogs}
      </div>
    );
  }

  return (
    <aside
      data-testid="restore-points-desktop-panel"
      aria-label={t('chat.restorePoints.title')}
      className="flex w-96 shrink-0 flex-col overflow-hidden border-l border-border bg-surface/95 backdrop-blur-xl"
    >
      <div className="flex shrink-0 flex-wrap items-center gap-x-2 gap-y-2 border-b border-border px-4 py-3">
        <span className="flex min-w-0 items-center gap-1.5">
          <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-mint-soft text-mint-ink shadow-decor-sm-mint">
            <History className="size-3.5" aria-hidden="true" />
          </span>
          <h2 className="shrink-0 text-sm font-bold text-foreground">
            {t('chat.restorePoints.title')}
          </h2>
          <span className="shrink-0 text-xs text-muted">
            {t('chat.restorePoints.experimental')}
          </span>
          <InfoHint
            content={t('chat.restorePoints.footerLimit')}
            label={t('chat.restorePoints.footerLimit')}
            hover
          />
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="outline"
            size="xs"
            disabled={saveDisabled}
            data-testid="restore-points-create"
            onClick={() => void handleSaveNow()}
          >
            {creating ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <History className="size-3.5" aria-hidden="true" />
            )}
            <span>{creating ? t('chat.restorePoints.saving') : t('chat.restorePoints.saveNow')}</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={t('chat.restorePoints.closePanel')}
            className="size-8 text-muted"
            onClick={onClose}
          >
            <X className="size-4" aria-hidden="true" />
          </Button>
        </span>
      </div>

      <p className="shrink-0 px-4 pb-1 pt-3 text-xs leading-relaxed text-muted">
        {t('chat.restorePoints.scopeNote')}
      </p>
      {statusBanners}

      <div className="min-h-0 flex-1 overflow-y-auto px-2.5 pb-3 pt-2">
        {listContent}
      </div>
      {dialogs}
    </aside>
  );
};
