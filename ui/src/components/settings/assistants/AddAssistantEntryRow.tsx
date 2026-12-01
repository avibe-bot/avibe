import React from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Plus } from 'lucide-react';

import { Button } from '@/components/ui/button';

export type AddAssistantEntrySurface = 'settings' | 'setup';

/**
 * Shared "Add another assistant" entry row used in two places:
 * 1. Bottom of Settings › Backends (`surface="settings"`), matching `SettingsResourceRow` geometry.
 * 2. Bottom of Setup wizard's expanded More assistants (`surface="setup"`), filling the slot left by #4507.
 */
export const AddAssistantEntryRow: React.FC<{
  surface: AddAssistantEntrySurface;
  onAdd: () => void;
  disabled?: boolean;
}> = ({ surface, onAdd, disabled = false }) => {
  const { t } = useTranslation();
  const title = t('settings.backends.addAssistant.entryTitle');
  const note = t('settings.backends.addAssistant.entryNote');
  const action = t('settings.backends.addAssistant.entryAction');

  if (surface === 'setup') {
    return (
      <div
        className="onboarding-assistant onboarding-assistant-row"
        data-add-acp-entry="setup"
        aria-label={title}
      >
        <div className="onboarding-card-identity onboarding-row-main">
          <span
            className="onboarding-card-logo inline-flex items-center justify-center rounded-md bg-mint-soft text-mint-ink"
            aria-hidden="true"
          >
            <Plus size={16} />
          </span>
          <div className="onboarding-row-meta">
            <div className="onboarding-assistant-headline">
              <span className="onboarding-card-name">{title}</span>
            </div>
            <p className="onboarding-assistant-note">{note}</p>
          </div>
          <div className="onboarding-assistant-enable">
            <Button
              type="button"
              variant="secondary"
              className="onboarding-row-action"
              onClick={onAdd}
              disabled={disabled}
            >
              <Plus size={13} />
              <span>{action}</span>
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      data-add-acp-entry="settings"
      className="flex flex-col gap-4 rounded-xl border border-dashed border-border-strong bg-surface/60 px-5 py-4 transition-colors shadow-elevation-0 hover:border-mint/50 hover:bg-surface md:flex-row md:items-center"
    >
      <div className="flex min-w-0 flex-1 items-center gap-4">
        <div className="flex size-11 shrink-0 items-center justify-center rounded-[10px] bg-mint-soft text-mint-ink">
          <Plus size={20} />
        </div>
        <div className="flex min-w-0 flex-col gap-1">
          <span className="text-[15px] font-semibold text-foreground">{title}</span>
          <p className="text-[12px] leading-snug text-muted">{note}</p>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3 md:shrink-0 md:justify-end">
        <Button type="button" variant="secondary" size="xs" onClick={onAdd} disabled={disabled}>
          <Plus className="size-3.5" />
          {action}
          <ChevronRight className="size-3.5" />
        </Button>
      </div>
    </div>
  );
};
