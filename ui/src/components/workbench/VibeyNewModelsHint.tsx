// Quiet hint at the foot of Vibey's model menu when the user's Sources newly
// list a first-party chat model that is not in the menu yet.
// ui/design: models/new-models-hint/one
import { useEffect, useId, useRef, type ReactNode } from 'react';
import { ChevronDown, Loader2, X } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import type { ModelCandidate } from '../settings/models/types';
import { Button } from '../ui/button';

export interface VibeyNewModelsHintProps {
  models: readonly ModelCandidate[];
  open: boolean;
  addingId: string | null;
  onToggle: () => void;
  onAdd: (candidate: ModelCandidate) => void;
  onDismiss: () => void;
  renderModelName: (label: string) => ReactNode;
}

const candidateLabel = (model: ModelCandidate): string => model.display_name || model.id;

/** 「添加」 at a new model's row end: a label in the cyan of 「+ 添加模型」, not
 *  a button of its own; the whole row is the target. */
const AddLabel: React.FC<{ busy?: boolean }> = ({ busy = false }) => {
  const { t } = useTranslation();
  return (
    <span data-hint-add="" className="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium text-cyan-ink">
      {busy && <Loader2 className="size-3 animate-spin" aria-hidden="true" />}
      {t('chat.picker.newModelAdd')}
    </span>
  );
};

/** A new model's row, tapped anywhere to add it: shaped like the model rows above, 40px tall on a phone. */
const NewModelButton: React.FC<{
  disabled?: boolean;
  onClick: () => void;
  children: ReactNode;
}> = ({ disabled, onClick, children }) => (
  <Button
    type="button"
    variant="ghost"
    size="sm"
    disabled={disabled}
    onClick={onClick}
    className="h-auto min-w-0 flex-1 justify-start gap-2 rounded px-2 py-1.5 text-left text-[12px] font-normal text-foreground hover:bg-cyan/[0.08] max-md:min-h-10"
  >
    {children}
  </Button>
);

/** The close control: one tap and the row never comes back for these models. Hover or focus names it.
 *  On a phone its target is 40px and it keeps 12px from the row it closes, so a missed 「添加」 does not
 *  end the hint for good. */
const CloseControl: React.FC<{ disabled?: boolean; onDismiss: () => void }> = ({ disabled, onDismiss }) => {
  const { t } = useTranslation();
  const tipId = useId();
  const label = t('chat.picker.newModelsDismiss');
  return (
    <span className="group/hint-close relative shrink-0 max-md:-mr-2">
      <Button
        type="button"
        variant="ghost"
        size="2xs"
        aria-label={label}
        aria-describedby={tipId}
        data-hint-close=""
        disabled={disabled}
        onClick={onDismiss}
        className="w-6 px-0 text-muted hover:text-foreground max-md:size-10"
      >
        <X />
      </Button>
      <span
        id={tipId}
        role="tooltip"
        className="pointer-events-none absolute bottom-full right-0 z-50 mb-1.5 whitespace-nowrap rounded-md bg-foreground px-2.5 py-1.5 text-[11px] leading-snug text-background opacity-0 shadow-elevation-2 transition-opacity group-hover/hint-close:opacity-100 group-has-[:focus-visible]/hint-close:opacity-100"
      >
        {label}
      </span>
    </span>
  );
};

/** The count line: 「有 2 个新模型可以添加」 with its chevron and ×. */
const CountLine: React.FC<{
  count: number;
  open: boolean;
  disabled?: boolean;
  onToggle: () => void;
  onDismiss: () => void;
}> = ({ count, open, disabled, onToggle, onDismiss }) => {
  const { t } = useTranslation();
  return (
    <div className="flex items-center gap-1 pr-0.5 max-md:gap-3">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        aria-expanded={open}
        disabled={disabled}
        onClick={onToggle}
        className="h-auto min-w-0 flex-1 justify-start gap-1 rounded px-2 py-1.5 text-left text-[11px] font-medium text-muted hover:bg-wash hover:text-foreground max-md:min-h-10"
      >
        <span className="truncate">{t('chat.picker.newModelsAvailable', { count })}</span>
        <ChevronDown aria-hidden className={clsx('size-3 shrink-0 transition-transform', open && 'rotate-180')} />
      </Button>
      <CloseControl disabled={disabled} onDismiss={onDismiss} />
    </div>
  );
};

/** Closed, the hint is one line in the model list's pinned foot, above 添加模型: one model named with
 *  「添加」, or a count that opens. Pinned, so every opened menu shows it, however long the list. */
export const NewModelsLine: React.FC<Omit<VibeyNewModelsHintProps, 'renderModelName'>> = ({
  models,
  open,
  addingId,
  onToggle,
  onAdd,
  onDismiss,
}) => {
  const { t } = useTranslation();
  const busy = addingId !== null;
  if (models.length === 0 || (models.length > 1 && open)) return null;
  if (models.length === 1) {
    const model = models[0];
    const label = candidateLabel(model);
    return (
      <div data-new-models="" className="mt-1 flex items-center gap-1 pr-0.5 max-md:gap-3">
        <NewModelButton disabled={busy} onClick={() => onAdd(model)}>
          <span className="flex min-w-0 flex-1 items-baseline gap-1.5">
            <span className="shrink-0 text-[11px] font-medium text-muted">{t('chat.picker.newModel')}</span>
            <span className="truncate font-semibold" title={model.id}>{label}</span>
          </span>
          <AddLabel busy={addingId === model.id} />
        </NewModelButton>
        <CloseControl disabled={busy} onDismiss={onDismiss} />
      </div>
    );
  }
  return (
    <div data-new-models="" className="mt-1">
      <CountLine count={models.length} open={false} disabled={busy} onToggle={onToggle} onDismiss={onDismiss} />
    </div>
  );
};

/** Opened, the hint is one block that reads top to bottom, the count line and then the names under it,
 *  at the end of the list. It scrolls with the list, so the names never crowd the models out of a
 *  phone's 40vh column; opening brings it into view. Dividers above (its own) and below (the foot's). */
export const NewModelsOpened: React.FC<VibeyNewModelsHintProps> = ({
  models,
  open,
  addingId,
  onToggle,
  onAdd,
  onDismiss,
  renderModelName,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const visible = models.length > 1 && open;
  useEffect(() => {
    if (visible) containerRef.current?.scrollIntoView?.({ block: 'nearest' });
  }, [visible]);
  if (!visible) return null;
  const busy = addingId !== null;
  return (
    <div
      ref={containerRef}
      data-new-models=""
      data-new-models-open=""
      className="-mx-1.5 mt-1 flex flex-col border-t border-border px-1.5 py-1"
    >
      <CountLine count={models.length} open disabled={busy} onToggle={onToggle} onDismiss={onDismiss} />
      {models.map((model) => {
        const label = candidateLabel(model);
        return (
          <NewModelButton key={model.id} disabled={busy} onClick={() => onAdd(model)}>
            <span className="flex min-w-0 flex-1 flex-col">
              <span className="whitespace-normal break-words font-semibold leading-snug">
                {renderModelName(label)}
              </span>
              {label !== model.id && (
                <span className="whitespace-normal break-words font-mono text-[10px] leading-snug text-muted">
                  {model.id}
                </span>
              )}
            </span>
            <AddLabel busy={addingId === model.id} />
          </NewModelButton>
        );
      })}
    </div>
  );
};
