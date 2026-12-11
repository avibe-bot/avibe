import * as React from 'react';
import { Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { ResponsiveMenu } from '@/components/ui/responsive-menu';
import { cn } from '@/lib/utils';
import { FamilyEffortChips } from './FamilyEffortChips';
import { HostedCapabilityChips } from './HostedCapabilityChips';
import type { ModelCapability } from './hostedTools';
import type { HostedToolName, SuppliedModel } from './types';

const ManualModelMenu = React.memo(function ManualModelMenu({
  model,
  removeLabel,
  busy,
  onRemove,
}: {
  model: SuppliedModel;
  removeLabel: string;
  busy: boolean;
  onRemove: (model: SuppliedModel) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = React.useState(false);
  return (
    <ResponsiveMenu
      open={open}
      onOpenChange={setOpen}
      sheetTitle={model.id}
      className="w-40"
      trigger={
        <button
          type="button"
          disabled={busy}
          aria-label={removeLabel}
          title={removeLabel}
          className="model-hub-source-row-action grid place-items-center text-destructive-ink hover:bg-destructive/[0.08]"
        >
          <Trash2 className="size-3.5" />
        </button>
      }
    >
      <button
        type="button"
        role="menuitem"
        className="flex w-full items-center rounded-md px-2.5 py-2 text-left text-[12px] font-semibold text-destructive-ink hover:bg-destructive/[0.08]"
        onClick={() => {
          setOpen(false);
          onRemove(model);
        }}
      >
        {t('settings.models.sourceDetail.row.remove')}
      </button>
    </ResponsiveMenu>
  );
});

export const SourceModelRow = React.memo(function SourceModelRow({
  model,
  visible,
  displayName,
  displayedId,
  removeLabel,
  familyEfforts,
  capabilities,
  showFamilyEfforts,
  showCapabilities,
  isAdded,
  removeFailureRetryRead,
  busy,
  pendingTools,
  onClearTool,
  onClearEffort,
  onRemove,
  onRetryRemove,
}: {
  model: SuppliedModel;
  visible: boolean;
  displayName: string | null;
  displayedId: string;
  removeLabel: string;
  familyEfforts: string[];
  capabilities: ModelCapability[];
  showFamilyEfforts: boolean;
  showCapabilities: boolean;
  isAdded: boolean;
  /** `null` when this row has no removal failure; otherwise the failure's `retryRead` flag. */
  removeFailureRetryRead: boolean | null;
  busy: boolean;
  pendingTools: ReadonlySet<HostedToolName>;
  onClearTool?: (tool: HostedToolName, modelId: string) => void;
  onClearEffort: (modelId: string, effort: string) => void;
  onRemove: (model: SuppliedModel) => void;
  onRetryRemove: (model: SuppliedModel, retryRead: boolean) => void;
}) {
  const { t } = useTranslation();
  const hasAction = removeFailureRetryRead !== null || model.origin === 'manual';

  const handleClearTool = React.useMemo(
    () => (onClearTool ? (tool: HostedToolName) => onClearTool(tool, model.id) : undefined),
    [model.id, onClearTool],
  );
  const handleClearEffort = React.useCallback(
    (effort: string) => {
      onClearEffort(model.id, effort);
    },
    [model.id, onClearEffort],
  );
  const handleRetryClick = React.useCallback(() => {
    if (removeFailureRetryRead !== null) onRetryRemove(model, removeFailureRetryRead);
  }, [model, onRetryRemove, removeFailureRetryRead]);

  return (
    <div
      data-model-id={model.id}
      hidden={!visible}
      className="model-hub-source-table-row grid gap-3 border-b border-border last:border-b-0 md:items-center md:gap-y-0"
    >
      {displayName ? (
        <span className="model-hub-source-identity">
          <span className="flex min-w-0 items-center gap-2">
            <span className="model-hub-source-name">{displayName}</span>
            {model.origin !== 'discovered' && (
              <span className="model-hub-source-pill model-hub-source-entry-pill model-hub-source-entry-pill--manual w-fit rounded-full border font-semibold">
                {t('settings.models.sourceDetail.entry.manual')}
              </span>
            )}
            {isAdded && (
              <span className="model-hub-accent-pill--mint model-hub-source-pill rounded-full border px-2 py-0.5 font-semibold">
                {t('settings.models.sourceDetail.refetch.added')}
              </span>
            )}
          </span>
          <span className="model-hub-source-id font-mono" title={displayedId}>{displayedId}</span>
        </span>
      ) : (
        <span className="flex min-w-0 items-center gap-2">
          <span
            className={cn(
              'model-hub-source-model font-mono text-foreground',
              showFamilyEfforts ? 'model-hub-source-model--full' : 'truncate',
            )}
            title={displayedId}
          >
            {displayedId}
          </span>
          {model.origin !== 'discovered' && (
            <span className="model-hub-source-pill model-hub-source-entry-pill model-hub-source-entry-pill--manual w-fit rounded-full border font-semibold">
              {t('settings.models.sourceDetail.entry.manual')}
            </span>
          )}
          {isAdded && (
            <span className="model-hub-accent-pill--mint model-hub-source-pill rounded-full border px-2 py-0.5 font-semibold">
              {t('settings.models.sourceDetail.refetch.added')}
            </span>
          )}
        </span>
      )}
      {showFamilyEfforts && (familyEfforts.length > 0 ? (
        <span className="model-hub-source-efforts min-w-0">
          <FamilyEffortChips efforts={familyEfforts} />
        </span>
      ) : (
        <span className="hidden sm:block" aria-hidden="true" />
      ))}
      {showCapabilities && (
        <span className="model-hub-source-capabilities min-w-0">
          <HostedCapabilityChips
            modelId={model.id}
            showMemberId={displayedId !== model.id}
            capabilities={capabilities}
            refusedEfforts={model.refused_efforts}
            pendingTools={pendingTools}
            sourceBusy={busy}
            onClearTool={handleClearTool}
            onClearEffort={handleClearEffort}
          />
        </span>
      )}
      <div className={cn('model-hub-source-row-actions flex items-center justify-end gap-1', showFamilyEfforts && !hasAction && 'hidden sm:flex')}>
        {removeFailureRetryRead !== null && (
          <span className="model-hub-source-tier inline-flex items-center gap-1 text-right text-destructive-ink">
            <span>{t('settings.models.sourceDetail.fail.removeModel')}</span>
            <button
              type="button"
              disabled={busy}
              onClick={handleRetryClick}
              className="font-semibold underline underline-offset-2"
            >
              {t('settings.models.sourceDetail.retry')}
            </button>
          </span>
        )}
        {model.origin === 'manual' && <ManualModelMenu model={model} removeLabel={removeLabel} busy={busy} onRemove={onRemove} />}
      </div>
    </div>
  );
});
