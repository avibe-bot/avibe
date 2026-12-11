import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, Loader2 } from 'lucide-react';
import clsx from 'clsx';

import type { VibeAgentBrief } from '../../context/ApiContext';
import { backendDisplayLabel, isConfiguredAssistantId } from '@/lib/agentBackends';
import { Button } from '../ui/button';
import { BackendAvatar } from '../visual/BackendIcon';
import type { AgentRouteValue } from './useAgentRouteTriggerData';

// The fast-mode bolt: a slim filled glyph, quiet enough to sit beside the
// chevron without competing with the route's name. Hollow while the last fast
// response did not confirm the tier: asked for, not filled. Colour comes from
// the caller.
const FAST_BOLT_PATH = 'M13.6 2.2 6.4 13.1h5l-1.5 8.7 7.7-11.4h-5.2z';

export const FastMark: React.FC<React.SVGProps<SVGSVGElement> & { hollow?: boolean }> = ({ className, hollow, ...props }) => (
  <svg
    viewBox="0 0 24 24"
    fill={hollow ? 'none' : 'currentColor'}
    aria-hidden={props['aria-label'] ? undefined : true}
    className={clsx('size-[11px] shrink-0', className)}
    {...props}
  >
    <path d={FAST_BOLT_PATH} {...(hollow ? { stroke: 'currentColor', strokeWidth: 1.8, strokeLinejoin: 'round' as const } : {})} />
  </svg>
);

export type AgentRouteTriggerProps = Omit<React.ButtonHTMLAttributes<HTMLButtonElement>, 'children'> & {
  compact: boolean;
  disabled?: boolean;
  saving?: boolean;
  triggerClassName?: string;
  triggerTitle?: string;
  backend: string;
  displayValue: AgentRouteValue;
  displayedAgent: VibeAgentBrief | null;
  displayedAgentIsArchivedDirectConfigured: boolean;
  agentLocked: boolean;
  showSwitchModelShortcutHint: boolean;
  lockedModel: string | null;
  lockedModelLabel: string | null;
  agentLabel: string;
  triggerLabel: string;
  currentModel?: string | null;
  currentModelLabel?: string | null;
  currentEffort?: string | null;
  fastActive: boolean;
  fastUnconfirmed: boolean;
};

export const AgentRouteTrigger = React.forwardRef<HTMLButtonElement, AgentRouteTriggerProps>(
  (
    {
      compact,
      disabled,
      saving,
      triggerClassName,
      triggerTitle,
      backend,
      displayValue,
      displayedAgent,
      displayedAgentIsArchivedDirectConfigured,
      agentLocked,
      showSwitchModelShortcutHint,
      lockedModel,
      lockedModelLabel,
      agentLabel,
      triggerLabel,
      currentModel,
      currentModelLabel,
      currentEffort,
      fastActive,
      fastUnconfirmed,
      className,
      onMouseDown,
      ...buttonProps
    },
    ref,
  ) => {
    const { t } = useTranslation();
    return (
      <Button
        ref={ref}
        type="button"
        variant="outline"
        disabled={disabled}
        title={triggerTitle}
        className={clsx(
          compact
            ? 'inline-flex h-9 min-w-0 items-center justify-start gap-1.5 rounded-lg border-transparent bg-transparent px-2 text-[12px] font-normal shadow-none hover:bg-wash'
            : 'inline-flex h-auto items-center justify-start gap-1.5 rounded-lg border-cyan/40 bg-surface-2 px-2.5 py-1.5 text-[12px] font-normal hover:bg-cyan/[0.06]',
          triggerClassName ?? (compact ? undefined : 'max-w-[62%]'),
          className,
        )}
        onMouseDown={(event) => {
          // Inside the composer's compact action row, keep focus on the input
          // through press -> release so HomeLayout does not reflow before click
          // opens the picker (the opened menu still moves focus intentionally).
          if (compact && event.button === 0 && !disabled) event.preventDefault();
          onMouseDown?.(event);
        }}
        {...buttonProps}
      >
        {/* The composer's quiet trigger names the route without the backend
            badge: the Agent name already implies it, and the menu shows it. */}
        {backend && !compact && (() => {
          const customBackendLabel = displayedAgentIsArchivedDirectConfigured
            ? (isConfiguredAssistantId(backend) && displayValue.agent_name === backend ? displayValue.agent_display_name : null)
            : (
                displayedAgent?.backend_display_name
                ?? (isConfiguredAssistantId(backend) && displayedAgent && displayedAgent.name === backend ? displayedAgent.display_name : null)
                ?? (isConfiguredAssistantId(backend) && displayValue.agent_name === backend ? displayValue.agent_display_name : null)
              );
          const hasCustomLabel = Boolean(customBackendLabel?.trim() && !isConfiguredAssistantId(customBackendLabel));
          const backendLabel = backendDisplayLabel(backend, customBackendLabel, t('common.removedAssistant'));
          if (isConfiguredAssistantId(backend) && backendLabel === triggerLabel) return null;
          return (
            <span
              title={backendLabel}
              className={clsx(
                'inline-flex max-w-[120px] shrink-0 items-center gap-1 rounded border border-cyan/30 bg-cyan/[0.08] px-1.5 py-0.5 font-mono text-[9px] font-bold text-cyan-ink',
                !hasCustomLabel && !isConfiguredAssistantId(backend) && 'uppercase',
              )}
            >
              <BackendAvatar backend={backend} className="size-3 shrink-0" />
              <span className="truncate">{backendLabel}</span>
            </span>
          );
        })()}
        {compact ? (
          /* The composer's quiet trigger names who answers; whether that Agent is
             inherited from the default is the menu's Agent row to say. When the
             action row runs short (a phone with Queue and Stop showing), detail
             gives way before the Agent: effort first, then the model. Each detail
             part that no longer fits wraps onto a second line this one-line box
             clips, so a detail is either whole or gone — never an ellipsis. */
          <span
            data-route-trigger-parts=""
            className="flex h-5 min-w-0 flex-wrap content-start items-center justify-end gap-x-1.5 overflow-hidden"
          >
            {/* The name keeps its line: detail wraps away first, and only a name
                wider than the whole row, or than 10rem, ends in an ellipsis. A
                locked Agent is not named: the model leads in its place. */}
            {agentLocked ? (
              <span
                className="h-5 min-w-0 max-w-40 truncate font-semibold leading-5 text-foreground"
                title={showSwitchModelShortcutHint ? undefined : (lockedModel && lockedModelLabel !== lockedModel ? lockedModel : undefined)}
              >
                {lockedModelLabel || t('chat.picker.model')}
              </span>
            ) : (
              <span className="h-5 min-w-0 max-w-40 truncate font-semibold leading-5 text-foreground">{agentLabel}</span>
            )}
            {currentModel && !agentLocked && (
              <span
                data-route-detail="model"
                className="h-5 shrink-0 whitespace-nowrap font-mono text-[10px] leading-5 text-muted before:mr-1.5 before:font-sans before:content-['·']"
                title={showSwitchModelShortcutHint ? undefined : (currentModelLabel !== currentModel ? currentModel : undefined)}
              >
                {currentModelLabel}
              </span>
            )}
            {currentEffort && (
              <span
                data-route-detail="effort"
                className="h-5 shrink-0 whitespace-nowrap text-[10px] capitalize leading-5 text-muted before:mr-1.5 before:content-['·']"
              >
                {t(`chat.picker.effortOptions.${currentEffort}`, { defaultValue: currentEffort })}
              </span>
            )}
          </span>
        ) : (
          <>
            <span className="truncate font-semibold text-foreground">{triggerLabel}</span>
            {currentModel && (
              <span
                className="truncate font-mono text-[10px] text-muted before:mr-1.5 before:font-sans before:content-['·']"
                title={currentModelLabel !== currentModel ? currentModel : undefined}
              >
                {currentModelLabel}
              </span>
            )}
            {currentEffort && (
              /* Localize via the same key the column uses so the closed trigger
                 doesn't show raw low/max in zh builds; unknown falls back to raw. */
              <span className="shrink-0 text-[10px] capitalize text-muted before:mr-1.5 before:content-['·']">
                {t(`chat.picker.effortOptions.${currentEffort}`, { defaultValue: currentEffort })}
              </span>
            )}
          </>
        )}
        {/* In-flight feedback replaces the chevron rather than greying the menu:
            the pick is already applied, so the user is watching a save, not
            waiting for their click to take effect. */}
        <span className="ml-auto flex shrink-0 items-center gap-0.5">
          {/* Outside the wrapping parts, so the mark never gives way: it says the
              route costs more, which a narrow row must not hide. */}
          {fastActive && <FastMark data-fast-mark="" aria-label={t('chat.picker.fastOn')} className="text-gold/60" />}
          {fastUnconfirmed && (
            <FastMark data-fast-mark="unconfirmed" aria-label={t('chat.picker.fastOnUnconfirmed')} hollow className="text-gold/70" />
          )}
          {saving ? (
            <Loader2 className="size-3 shrink-0 animate-spin text-muted" aria-label={t('common.saving')} />
          ) : (
            <ChevronDown className="size-3 shrink-0 text-muted" />
          )}
        </span>
      </Button>
    );
  },
);
AgentRouteTrigger.displayName = 'AgentRouteTrigger';
