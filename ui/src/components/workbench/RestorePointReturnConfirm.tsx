// Confirmation modal (desktop) / bottom sheet (phone) before returning to a restore point,
// plus the post-return transient status toast (ui/design: chat/restore-points/desktop-point-confirm*,
// phone-point-confirm*, desktop-after-return, phone-after-return).
// Dormant until the backend exposes return_available: true (B2/B3), wired to POST preview-return today.
import React, { useEffect, useState } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { AlertCircle, CheckCircle2, Loader2, RotateCcw, TriangleAlert, X } from 'lucide-react';

import { Button } from '../ui/button';
import { Checkbox } from '../ui/checkbox';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import {
  restorePointsApi,
  RestorePointsApiError,
  type RestorePointEntry,
  type RestorePointPreviewReturn,
  type RestorePointReturnResult,
} from './restorePointsApi';
import {
  formatRestorePointCostLine,
  formatRestorePointLabel,
  mapRestorePointError,
} from './restorePointsFormat';

export interface RestorePointReturnConfirmProps {
  open: boolean;
  variant: 'desktop' | 'phone';
  sessionId: string;
  /** Who goes back: the partner, or the Session's title. */
  name: string;
  point: RestorePointEntry | null;
  onOpenChange: (open: boolean) => void;
  onReturned: (result: RestorePointReturnResult, targetLabel: string) => void;
}

type PreviewState = {
  pointId: string;
  data: RestorePointPreviewReturn | null;
  errorCode: string | null;
};

export const RestorePointReturnConfirm: React.FC<RestorePointReturnConfirmProps> = ({
  open,
  variant,
  sessionId,
  name,
  point,
  onOpenChange,
  onReturned,
}) => {
  const { t, i18n } = useTranslation();
  const [previewState, setPreviewState] = useState<PreviewState | null>(null);
  const [savePresent, setSavePresent] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [submitErrorCode, setSubmitErrorCode] = useState<string | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);

  const activePointId = open && point ? point.id : null;

  // Reset per-point checkbox & submit error cleanly when a new target opens.
  const [prevPointId, setPrevPointId] = useState<string | null>(activePointId);
  if (prevPointId !== activePointId) {
    setPrevPointId(activePointId);
    setSavePresent(true);
    setSubmitErrorCode(null);
  }

  useEffect(() => {
    if (!activePointId) return;
    const controller = new AbortController();
    void restorePointsApi
      .previewReturn(sessionId, activePointId, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setPreviewState({ pointId: activePointId, data, errorCode: null });
        }
      })
      .catch((cause) => {
        if (!controller.signal.aborted) {
          const code = cause instanceof RestorePointsApiError ? cause.code : 'unavailable';
          setPreviewState({ pointId: activePointId, data: null, errorCode: code });
        }
      });
    return () => controller.abort();
  }, [sessionId, activePointId, reloadNonce]);

  if (!open || !point) return null;

  const targetName = formatRestorePointLabel(point, i18n.language, t);
  const preview = previewState?.pointId === point.id ? previewState.data : null;
  const previewError = previewState?.pointId === point.id ? previewState.errorCode : null;
  const previewLoading = !preview && !previewError;
  const isPresentSaved = preview?.present_is_point === true;
  const isBusy = preview?.busy_reason === 'busy';
  const isUnticked = !isPresentSaved && !savePresent;

  const handleConfirm = async () => {
    if (submitting || previewLoading || Boolean(previewError) || isBusy) return;
    setSubmitting(true);
    setSubmitErrorCode(null);
    try {
      const result = await restorePointsApi.returnToPoint(
        sessionId,
        point.id,
        isPresentSaved ? false : savePresent,
      );
      onReturned(result, targetName);
      onOpenChange(false);
    } catch (cause) {
      setSubmitErrorCode(cause instanceof RestorePointsApiError ? cause.code : 'unavailable');
    } finally {
      setSubmitting(false);
    }
  };

  const body = (
    <>
      {previewLoading ? (
        <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('chat.restorePoints.loadingPreview')}</span>
        </div>
      ) : previewError ? (
        <div className="flex flex-col gap-3">
          <div
            role="alert"
            className="flex items-start gap-2 rounded-xl border border-destructive/40 bg-destructive/10 px-3.5 py-3 text-xs leading-relaxed text-destructive-ink"
          >
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{mapRestorePointError(previewError, t)}</span>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => {
              setPreviewState(null);
              setReloadNonce((n) => n + 1);
            }}
            className="self-start"
          >
            {t('chat.restorePoints.retry')}
          </Button>
        </div>
      ) : preview ? (
        <>
          {isBusy && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-3 text-xs leading-snug text-gold-ink"
            >
              <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{t('chat.restorePoints.runningBanner')}</span>
            </div>
          )}

          <div className="flex flex-col gap-2 text-sm leading-relaxed text-foreground">
            <p>
              {preview.messages_removed > 0
                ? t(`chat.restorePoints.${preview.topics_forgotten === null ? 'confirmBodyLost' : 'confirmBodyLostMain'}`, {
                    count: preview.messages_removed,
                  })
                : t('chat.restorePoints.confirmBodyNoLost')}
            </p>
            {Boolean(preview.topics_forgotten) && <p>{t('chat.restorePoints.confirmTopics', { name })}</p>}
            <p className="text-xs text-muted">
              {t('chat.restorePoints.confirmScopeNote')}
            </p>
            <p className="flex items-center gap-2 pt-0.5 text-xs font-medium text-gold-ink">
              <span aria-hidden="true" className="size-2 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
              <span>{formatRestorePointCostLine(preview.tokens, preview.cost_usd, i18n.language, t)}</span>
            </p>
          </div>

          {isPresentSaved ? (
            <div className="flex items-start gap-2 rounded-xl border border-mint/35 bg-mint/10 px-3.5 py-3 text-xs leading-snug text-mint-ink">
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{t('chat.restorePoints.confirmPresentSaved')}</span>
            </div>
          ) : (
            <button
              type="button"
              role="checkbox"
              aria-checked={savePresent}
              disabled={submitting}
              data-testid="restore-point-autosave-toggle"
              onClick={() => setSavePresent((prev) => !prev)}
              className={clsx(
                'flex w-full items-start gap-3 rounded-xl border px-3.5 py-3 text-left transition-colors',
                variant === 'phone' && 'min-h-12',
                isUnticked
                  ? 'border-destructive/40 bg-destructive/10'
                  : 'border-mint/35 bg-mint-soft/40 hover:bg-mint-soft/60',
              )}
            >
              <Checkbox presentational checked={savePresent} className="mt-0.5" />
              <span className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="text-sm font-medium text-foreground">
                  {t('chat.restorePoints.confirmAutoSaveLabel')}
                </span>
                <span
                  className={clsx(
                    'inline-flex items-start gap-1.5 text-xs leading-snug',
                    isUnticked ? 'font-medium text-destructive-ink' : 'text-muted',
                  )}
                >
                  {isUnticked && <TriangleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />}
                  <span>
                    {t(`chat.restorePoints.${preview.topics_forgotten ? 'confirmAutoSaveConsequenceTopics' : 'confirmAutoSaveConsequence'}`, { name })}
                  </span>
                </span>
              </span>
            </button>
          )}
        </>
      ) : null}

      {submitErrorCode && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-xl border border-destructive/40 bg-destructive/10 px-3.5 py-2.5 text-xs leading-relaxed text-destructive-ink"
        >
          <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>{mapRestorePointError(submitErrorCode, t)}</span>
        </div>
      )}

      <div
        className={clsx(
          'flex items-center gap-2.5 pt-1',
          variant === 'desktop' ? 'justify-end' : 'pb-1',
        )}
      >
        <Button
          type="button"
          variant={variant === 'desktop' ? 'ghost' : 'outline'}
          disabled={submitting}
          onClick={() => onOpenChange(false)}
          className={clsx(variant === 'phone' && 'h-12 flex-1 text-sm')}
        >
          {t('common.cancel')}
        </Button>
        <Button
          type="button"
          variant={isUnticked ? 'destructive' : 'brand'}
          disabled={submitting || previewLoading || Boolean(previewError) || isBusy}
          data-testid="restore-point-confirm-return"
          onClick={() => void handleConfirm()}
          className={clsx(variant === 'phone' && 'h-12 flex-1 text-sm')}
        >
          {submitting ? (
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          ) : (
            <RotateCcw className="size-4" aria-hidden="true" />
          )}
          <span>
            {submitting
              ? t('chat.restorePoints.returning')
              : t('chat.restorePoints.confirmAction')}
          </span>
        </Button>
      </div>
    </>
  );

  const title = t('chat.restorePoints.confirmTitle', { name: targetName });

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (submitting && !next) return;
        onOpenChange(next);
      }}
    >
      <DialogContent
        className="max-w-md"
        mobileSheetHeight="content"
        closeLabel={t('common.close')}
        onEscapeKeyDown={(event) => {
          if (submitting) event.preventDefault();
        }}
        onPointerDownOutside={(event) => {
          if (submitting) event.preventDefault();
        }}
        onInteractOutside={(event) => {
          if (submitting) event.preventDefault();
        }}
      >
        <DialogHeader className="text-left">
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <div className="flex flex-col gap-4">{body}</div>
      </DialogContent>
    </Dialog>
  );
};

/** Transient toast overlay floating above the ChatPage composer after returning to a restore point. */
export const RestorePointReturnToast: React.FC<{
  message: string;
  placement: 'desktop' | 'phone';
  onDismiss: () => void;
}> = ({ message, placement, onDismiss }) => {
  const { t } = useTranslation();
  return (
    <div
      className={clsx(
        'pointer-events-none z-40 flex',
        placement === 'phone'
          ? 'fixed inset-x-3.5 bottom-32 justify-center'
          : 'absolute bottom-28 right-5 max-w-md justify-end',
      )}
    >
      <div
        role="status"
        className="pointer-events-auto flex w-full items-center gap-2.5 rounded-xl border border-mint/35 bg-card px-3.5 py-2.5 text-xs leading-snug text-foreground shadow-elevation-2"
      >
        <CheckCircle2 className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />
        <span className="min-w-0 flex-1 font-medium">{message}</span>
        <button
          type="button"
          aria-label={t('chat.restorePoints.dismissToast')}
          onClick={onDismiss}
          className={clsx(
            'grid shrink-0 place-items-center rounded-lg text-muted hover:text-foreground',
            placement === 'phone' ? '-my-2 -mr-2 size-11' : '-my-1 -mr-1.5 size-7',
          )}
        >
          <X className="size-4" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
};
