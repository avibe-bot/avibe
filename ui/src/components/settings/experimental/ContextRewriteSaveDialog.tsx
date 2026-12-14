// Save confirmation dialog for Settings › Experimental › Context rewrite.
// Matches the nodded save-confirm frame (settings/context-rewrite-desktop/save-confirm).
import React from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { AlertCircle, History, Info, Loader2, TriangleAlert } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import type { ContextBlockKind, ContextRewriteWarning } from './contextRewriteApi';
import { formatAutoPointPreviewName, formatBlockRoleLabel } from './contextRewriteFormat';
import { ContextChangeBadge, type ContextChangeKind } from './ContextRewriteMeter';
import { CTX_ROLE_TONE } from './contextRewriteStyles';

export type SaveSummaryItem = {
  id: string;
  kind: ContextBlockKind;
  change: ContextChangeKind;
  preview: string;
};

export interface ContextRewriteSaveDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  items: readonly SaveSummaryItem[];
  costLine: string;
  warnings: readonly ContextRewriteWarning[];
  restorePointsEnabled: boolean;
  saveEnabled: boolean;
  saving: boolean;
  errorMessage: string | null;
  autoPointPreviewName?: string;
  onConfirm: () => void;
}

export const ContextRewriteSaveDialog: React.FC<ContextRewriteSaveDialogProps> = ({
  open,
  onOpenChange,
  items,
  costLine,
  warnings,
  restorePointsEnabled,
  saveEnabled,
  saving,
  errorMessage,
  autoPointPreviewName,
  onConfirm,
}) => {
  const { t } = useTranslation();
  const pointName = autoPointPreviewName ?? formatAutoPointPreviewName(t);
  const adjacentWarnings = warnings.filter((warning) => warning.code === 'adjacent_role');
  const confirmDisabled = saving || !saveEnabled || !restorePointsEnabled || items.length === 0;

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (saving && !next) return;
        onOpenChange(next);
      }}
    >
      <DialogContent
        closeLabel={t('common.close')}
        mobileSheetHeight="content"
        className="content-start gap-3 sm:max-w-[520px]"
        data-context-save-dialog=""
        onEscapeKeyDown={(event) => {
          if (saving) event.preventDefault();
        }}
        onPointerDownOutside={(event) => {
          if (saving) event.preventDefault();
        }}
        onInteractOutside={(event) => {
          if (saving) event.preventDefault();
        }}
      >
        <DialogHeader className="text-left">
          <DialogTitle>{t('settings.experimental.contextRewrite.saveConfirmTitle')}</DialogTitle>
          <DialogDescription>
            {t('settings.experimental.contextRewrite.saveConfirmSubtitle')}
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-3">
          <ul className="flex max-h-[220px] flex-col overflow-y-auto rounded-xl border border-edge bg-surface shadow-elevation-0">
            {items.map((item) => (
              <li
                key={item.id}
                className="flex items-center gap-2.5 border-b border-border px-3.5 py-2.5 last:border-b-0"
              >
                <ContextChangeBadge change={item.change} />
                <span className={clsx('shrink-0 text-[11px] font-semibold', CTX_ROLE_TONE[item.kind].text)}>
                  {formatBlockRoleLabel(item.kind, t)}
                </span>
                <span
                  className={clsx(
                    'min-w-0 truncate text-[12.5px]',
                    item.change === 'deleted'
                      ? 'text-muted line-through'
                      : 'text-foreground/90',
                  )}
                >
                  {item.preview || t('settings.experimental.contextRewrite.emptyPreview')}
                </span>
              </li>
            ))}
          </ul>

          {restorePointsEnabled ? (
            <p className="flex items-center gap-2 rounded-lg border border-mint/35 bg-mint-soft/60 px-3.5 py-2.5 text-[12.5px] text-mint-ink">
              <History className="size-4 shrink-0" aria-hidden="true" />
              <span>
                {t('settings.experimental.contextRewrite.saveAutoPointLine', { name: pointName })}
              </span>
            </p>
          ) : (
            <div
              role="alert"
              className="flex flex-col gap-1.5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[12.5px] text-gold-ink"
            >
              <span className="flex items-center gap-2 font-medium">
                <TriangleAlert className="size-4 shrink-0" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.errors.needsRestorePoints')}
              </span>
              <Link
                to="/settings/experimental"
                className="w-fit font-medium text-cyan-ink hover:underline"
              >
                {t('settings.experimental.contextRewrite.openExperimentalSettings')}
              </Link>
            </div>
          )}

          {adjacentWarnings.length > 0 && (
            <p className="flex items-start gap-2 rounded-lg border border-gold/35 bg-gold/10 px-3.5 py-2 text-[12px] text-gold-ink">
              <TriangleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>{t('settings.experimental.contextRewrite.warningAdjacentRole')}</span>
            </p>
          )}

          <p className="flex items-center gap-2 px-1 text-[12.5px] font-medium text-gold-ink">
            <span className="size-2 shrink-0 rounded-full bg-gold" aria-hidden="true" />
            <span>{costLine}</span>
          </p>

          {restorePointsEnabled && !saveEnabled && (
            <p className="flex items-start gap-2 rounded-lg border border-cyan/25 bg-cyan-soft/60 px-3.5 py-2.5 text-[12px] leading-relaxed text-foreground/85">
              <Info className="mt-0.5 size-4 shrink-0 text-cyan-ink" aria-hidden="true" />
              <span>{t('settings.experimental.contextRewrite.saveDormantNote')}</span>
            </p>
          )}

          {errorMessage && (
            <p
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-destructive/35 bg-destructive/10 px-3.5 py-2 text-[12px] text-destructive-ink"
            >
              <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{errorMessage}</span>
            </p>
          )}
        </div>

        <DialogFooter className="flex-row gap-2.5 pt-1 sm:justify-end">
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-12 flex-1 sm:h-8 sm:flex-none sm:border-transparent sm:bg-transparent sm:hover:bg-wash"
            disabled={saving}
            onClick={() => onOpenChange(false)}
          >
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            variant="brand"
            size="sm"
            className="h-12 flex-1 sm:h-8 sm:flex-none"
            data-context-save-confirm=""
            disabled={confirmDisabled}
            onClick={onConfirm}
          >
            {saving && <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />}
            {saving
              ? t('settings.experimental.contextRewrite.saving')
              : t('settings.experimental.contextRewrite.saveAndApply')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
