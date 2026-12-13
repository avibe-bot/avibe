// Vibey model + reasoning-effort picker for Information cocoon simple mode.
// Reuses the exact same Vibey catalog (`loadBackendModelsWithRefresh(api, 'vibey', ...)`)
// and effort resolution (`resolveEffortOptions`, `compatibleEffort`, `refusedSavedEffort`)
// as the Session route picker (`AgentRoutePickerMenu`).
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, Loader2, Search, Sparkles, TriangleAlert, X } from 'lucide-react';

import { useApi } from '@/context/ApiContext';
import {
  loadBackendModelsWithRefresh,
  modelOptionLabel,
  supersedesHubAnswer,
  type BackendModels,
} from '@/lib/backendModels';
import {
  compatibleEffort,
  refusedSavedEffort,
  resolveEffortOptions,
} from '@/lib/effortOptions';
import { rememberModelLabels, useRememberedModelLabel } from '@/lib/modelLabelMemory';
import { ResponsiveMenu } from '@/components/ui/responsive-menu';
import { AgentRouteTrigger } from '@/components/workbench/AgentRouteTrigger';

export interface SourceFilterModelPickerProps {
  model: string;
  effort: string | null;
  disabled?: boolean;
  defaultOpen?: boolean;
  /** Desktop Variant A uses the chat composer's AgentRouteTrigger at its natural width. */
  variant?: 'default' | 'route-trigger';
  onChange: (next: { model: string; effort: string | null }) => void;
}

export const SourceFilterModelPicker: React.FC<SourceFilterModelPickerProps> = ({
  model,
  effort,
  disabled = false,
  defaultOpen = false,
  variant = 'default',
  onChange,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const [open, setOpen] = useState(defaultOpen);
  const [query, setQuery] = useState('');
  const [catalog, setCatalog] = useState<BackendModels | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const [status, setStatus] = useState<'loading' | 'ready' | 'failed'>('loading');
  const knownHubRef = useRef(false);

  // Load once on mount (so the closed row shows the human label) and refresh
  // whenever the picker opens or the user clicks Retry.
  useEffect(() => {
    const cancel = loadBackendModelsWithRefresh(
      api,
      'vibey',
      (result) => {
        const knownHub = knownHubRef.current;
        if (result.effortMenus !== undefined || result.catalogSource === 'assistant_trial') {
          knownHubRef.current = true;
        } else if (!result.hubUnread) {
          knownHubRef.current = false;
        }
        setStatus('ready');
        if (!supersedesHubAnswer(result, knownHub)) return;
        setCatalog(result);
        rememberModelLabels('vibey', result.modelLabels ?? {});
      },
      () => {
        setStatus('failed');
      },
    );
    return cancel;
  }, [api, open, reloadNonce]);

  const models = useMemo(() => catalog?.models ?? [], [catalog?.models]);
  const modelLabels = useMemo(() => catalog?.modelLabels ?? {}, [catalog?.modelLabels]);
  const reasoningOptions = catalog?.reasoningOptions;
  const effortMenus = catalog?.effortMenus;
  const loading = status === 'loading';
  const loadFailed = status === 'failed';

  const effortLabel = useCallback(
    (value: string) => t(`chat.picker.effortOptions.${value}`, { defaultValue: value }),
    [t],
  );

  const rememberedLabel = useRememberedModelLabel('vibey', model);

  const formatModelName = useCallback(
    (id: string) => {
      if (!id) return '';
      if (modelLabels[id]) return modelLabels[id];
      if (id === model && rememberedLabel) return rememberedLabel;
      return modelOptionLabel(id, modelLabels);
    },
    [model, modelLabels, rememberedLabel],
  );

  const staleSavedModel = Boolean(catalog && model && !models.includes(model));
  const showSearch = models.length > 6;

  const filteredModels = useMemo(() => {
    const trimmed = query.trim().toLowerCase();
    if (!trimmed) return models;
    return models.filter((id) => {
      const label = formatModelName(id).toLowerCase();
      return id.toLowerCase().includes(trimmed) || label.includes(trimmed);
    });
  }, [models, query, formatModelName]);

  const activeEffortOptions = useMemo(() => {
    if (!model) return [];
    return resolveEffortOptions('vibey', model, reasoningOptions);
  }, [model, reasoningOptions]);

  const refusedEffort = useMemo(
    () => refusedSavedEffort(effort, model, effortMenus),
    [effort, model, effortMenus],
  );

  const selectModel = (nextModel: string) => {
    const nextOptions = resolveEffortOptions('vibey', nextModel, reasoningOptions);
    const nextEffort = effort ? compatibleEffort(effort, nextOptions) : null;
    onChange({ model: nextModel, effort: nextEffort });
    if (nextOptions.length === 0) {
      setOpen(false);
    }
  };

  const selectEffort = (nextEffort: string | null) => {
    if (!model) return;
    onChange({ model, effort: nextEffort });
    setOpen(false);
  };

  const triggerModelText = model
    ? formatModelName(model)
    : t('settings.experimental.sourceFilter.simple.modelPlaceholder');
  const triggerEffortText = model && effort ? effortLabel(effort) : null;

  const trigger = variant === 'route-trigger' ? (
    <AgentRouteTrigger
      compact={false}
      disabled={disabled}
      backend=""
      displayValue={{ agent_backend: 'vibey', model: triggerModelText, reasoning_effort: model ? effort : null }}
      displayedAgent={null}
      displayedAgentIsArchivedDirectConfigured={false}
      agentLocked={false}
      showSwitchModelShortcutHint={false}
      lockedModel={null}
      lockedModelLabel={null}
      agentLabel={triggerModelText}
      triggerLabel={triggerModelText}
      currentModel={null}
      currentEffort={model ? effort : null}
      fastActive={false}
      fastUnconfirmed={false}
      aria-label={t('settings.experimental.sourceFilter.simple.modelTitle')}
      data-testid="source-filter-model-trigger"
      triggerClassName={clsx(
        'h-9 max-w-none gap-2 px-3 text-[13px]',
        !model && '[&>span:first-child]:font-normal [&>span:first-child]:text-muted',
      )}
    />
  ) : (
    <button
      type="button"
      disabled={disabled}
      aria-label={t('settings.experimental.sourceFilter.simple.modelTitle')}
      data-testid="source-filter-model-trigger"
      className={clsx(
        'flex min-h-11 w-full items-center justify-between gap-2.5 rounded-xl border border-border bg-background px-3.5 py-2.5 text-left transition',
        disabled
          ? 'cursor-not-allowed opacity-60'
          : 'hover:border-border-strong hover:bg-wash/40',
      )}
    >
      <span className="flex min-w-0 items-center gap-2">
        <Sparkles className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />
        <span className={clsx('truncate text-[13.5px] font-medium', model ? 'text-foreground' : 'text-muted')}>
          {triggerModelText}
        </span>
        {triggerEffortText && (
          <>
            <span className="size-1 shrink-0 rounded-full bg-border-strong" aria-hidden="true" />
            <span className="shrink-0 rounded-md bg-wash px-1.5 py-0.5 text-[11.5px] font-medium text-muted">
              {triggerEffortText}
            </span>
          </>
        )}
      </span>
      <ChevronDown
        className={clsx('size-4 shrink-0 text-muted transition-transform', open && 'rotate-180')}
        aria-hidden="true"
      />
    </button>
  );

  return (
    <ResponsiveMenu
      open={open}
      onOpenChange={(next) => {
        if (disabled) return;
        if (next) setQuery('');
        setOpen(next);
      }}
      trigger={trigger}
      sheetTitle={t('settings.experimental.sourceFilter.simple.modelPickerTitle')}
      align="start"
      className="w-[min(380px,calc(100vw-2rem))] p-0"
    >
      <div className="flex flex-col" data-testid="source-filter-model-menu">
        {showSearch && (
          <div className="border-b border-border px-3 py-2">
            <div className="relative flex items-center">
              <Search className="pointer-events-none absolute left-2.5 size-3.5 text-muted" aria-hidden="true" />
              <input
                type="text"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder={t('settings.experimental.sourceFilter.simple.modelSearchPlaceholder')}
                className="h-9 w-full rounded-lg border border-border bg-background pl-8 pr-8 text-[13px] text-foreground placeholder:text-muted focus:border-mint focus:outline-none"
              />
              {query && (
                <button
                  type="button"
                  aria-label={t('common.clear', { defaultValue: 'Clear' })}
                  onClick={() => setQuery('')}
                  className="absolute right-2 grid size-6 place-items-center rounded text-muted hover:text-foreground"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
          </div>
        )}

        <div className="max-h-[280px] overflow-y-auto p-1.5">
          {loading && models.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-6 text-[12.5px] text-muted">
              <Loader2 className="size-4 animate-spin" aria-hidden="true" />
              <span>{t('settings.experimental.sourceFilter.simple.modelLoading')}</span>
            </div>
          ) : loadFailed && models.length === 0 ? (
            <div className="space-y-2 px-3 py-4 text-center">
              <p className="text-[12.5px] text-destructive-ink">
                {t('settings.experimental.sourceFilter.simple.modelLoadFailed')}
              </p>
              <button
                type="button"
                onClick={() => {
                  setStatus('loading');
                  setReloadNonce((n) => n + 1);
                }}
                className="rounded-lg border border-border bg-surface px-3 py-1.5 text-[12px] font-medium text-foreground hover:bg-wash"
              >
                {t('settings.experimental.sourceFilter.picker.retry')}
              </button>
            </div>
          ) : (
            <>
              {staleSavedModel && (
                <div className="mb-1 rounded-lg border border-gold/40 bg-gold/10 px-2.5 py-2">
                  <div className="flex items-center justify-between gap-2 text-[12.5px] font-medium text-foreground">
                    <span className="truncate">{formatModelName(model)}</span>
                    <Check className="size-3.5 shrink-0 text-mint-ink" aria-hidden="true" />
                  </div>
                  <p className="mt-0.5 text-[11px] leading-snug text-gold-ink">
                    {t('settings.experimental.sourceFilter.simple.modelCustomHint')}
                  </p>
                </div>
              )}

              {filteredModels.length === 0 ? (
                <p className="px-3 py-5 text-center text-[12.5px] text-muted">
                  {t('settings.experimental.sourceFilter.simple.modelEmpty')}
                </p>
              ) : (
                <div className="flex flex-col gap-0.5" role="listbox" aria-label={t('settings.experimental.sourceFilter.simple.modelTitle')}>
                  {filteredModels.map((id) => {
                    const selected = id === model;
                    const displayName = formatModelName(id);
                    const subId = displayName !== id ? id : null;
                    return (
                      <button
                        key={id}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        onClick={() => selectModel(id)}
                        className={clsx(
                          'flex min-h-10 w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left transition',
                          selected
                            ? 'bg-mint-soft text-foreground'
                            : 'text-foreground hover:bg-wash',
                        )}
                      >
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-[13px] font-medium">{displayName}</span>
                          {subId && (
                            <span className="block truncate font-mono text-[11px] text-muted">{subId}</span>
                          )}
                        </span>
                        {selected && <Check className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />}
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </div>

        {model && (activeEffortOptions.length > 0 || refusedEffort) && (
          <div className="border-t border-border bg-wash/35 px-3 py-2.5">
            <div className="mb-1.5 text-[11px] font-semibold text-muted">
              {t('settings.experimental.sourceFilter.simple.effortLabel')}
            </div>
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label={t('settings.experimental.sourceFilter.simple.effortLabel')}>
              <button
                type="button"
                role="radio"
                aria-checked={effort === null}
                onClick={() => selectEffort(null)}
                className={clsx(
                  'min-h-8 rounded-lg border px-2.5 py-1 text-[12px] font-medium transition',
                  effort === null
                    ? 'border-mint-border bg-mint-soft text-mint-ink'
                    : 'border-border bg-surface text-muted hover:text-foreground',
                )}
              >
                {t('settings.experimental.sourceFilter.simple.effortDefault')}
              </button>
              {refusedEffort && (
                <button
                  type="button"
                  role="radio"
                  aria-checked={effort === refusedEffort}
                  onClick={() => selectEffort(refusedEffort)}
                  className="inline-flex min-h-8 items-center gap-1 rounded-lg border border-gold/40 bg-gold/10 px-2.5 py-1 text-[12px] font-medium text-gold-ink"
                >
                  <TriangleAlert className="size-3 shrink-0" aria-hidden="true" />
                  <span>{effortLabel(refusedEffort)}</span>
                </button>
              )}
              {activeEffortOptions.map((opt) => {
                const selected = effort === opt;
                return (
                  <button
                    key={opt}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => selectEffort(opt)}
                    className={clsx(
                      'min-h-8 rounded-lg border px-2.5 py-1 text-[12px] font-medium transition',
                      selected
                        ? 'border-mint-border bg-mint-soft text-mint-ink'
                        : 'border-border bg-surface text-muted hover:text-foreground',
                    )}
                  >
                    {effortLabel(opt)}
                  </button>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </ResponsiveMenu>
  );
};
