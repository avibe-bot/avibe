import { Suspense, useCallback, useState } from 'react';

import { actionShortcutMatches } from '../../lib/actionShortcuts';
import { isComposingKey } from '../../lib/imeComposition';
import { preloadableLazy } from '../../lib/preloadableLazy';
import { useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { ErrorBoundary } from '../ui/error-boundary';
import { isConversationShortcutBlocked } from './chatShortcuts';
import { AgentRouteTrigger } from './AgentRouteTrigger';
import {
  useAgentRouteTriggerData,
  type AgentRoutePatch,
  type AgentRoutePickerProps,
  type AgentRouteValue,
} from './useAgentRouteTriggerData';

export type { AgentRoutePatch, AgentRoutePickerProps, AgentRouteValue };

export const LazyAgentRoutePickerMenu = preloadableLazy(() =>
  import('./AgentRoutePickerMenu').then((module) => module.AgentRoutePickerMenu),
);

/**
 * Lightweight closed-state trigger shell for `AgentRoutePicker`.
 * Keeps Radix Popover/Dialog, model catalog APIs, and the full route picker
 * menu off the first-load bundle until the user interacts with the picker
 * (or idle prefetch loads it in the background).
 */
export const AgentRoutePicker: React.FC<AgentRoutePickerProps> = (props) => {
  const {
    value,
    agents,
    defaultLabel,
    defaultRoute,
    isDefaultRoute,
    saving,
    disabled,
    triggerClassName,
    presentation = 'columns',
    speed = null,
    onSpeedChange,
    agentLocked = false,
    shortcutEnabled = false,
  } = props;
  const [menuState, setMenuState] = useState<{ open: boolean; keyboardNav: boolean } | null>(null);
  const triggerData = useAgentRouteTriggerData({
    value,
    agents,
    defaultLabel,
    defaultRoute,
    isDefaultRoute,
    disabled,
    presentation,
    speed,
    onSpeedChange,
    agentLocked,
    shortcutEnabled,
    open: false,
  });

  const preload = useCallback(() => {
    void LazyAgentRoutePickerMenu.preload().catch(() => undefined);
  }, []);

  useRouteSurfaceWindowEvent(
    'keydown',
    (event) => {
      if (!triggerData.compact || !shortcutEnabled || disabled) return;
      if (event.defaultPrevented || event.repeat || isComposingKey(event)) return;
      if (!actionShortcutMatches(event, triggerData.switchModelShortcut)) return;
      const target = event.target instanceof Element ? event.target : null;
      if (
        isConversationShortcutBlocked(target)
        || Boolean(document.querySelector('[data-mention-picker]'))
      ) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      setMenuState({ open: true, keyboardNav: true });
    },
    menuState === null && triggerData.compact && Boolean(shortcutEnabled) && !disabled,
    true,
  );

  const closedTrigger = (
    <AgentRouteTrigger
      compact={triggerData.compact}
      disabled={disabled}
      saving={saving}
      triggerClassName={triggerClassName}
      triggerTitle={triggerData.triggerTitle}
      backend={triggerData.backend}
      displayValue={triggerData.displayValue}
      displayedAgent={triggerData.displayedAgent}
      displayedAgentIsArchivedDirectConfigured={triggerData.displayedAgentIsArchivedDirectConfigured}
      agentLocked={agentLocked}
      showSwitchModelShortcutHint={triggerData.showSwitchModelShortcutHint}
      lockedModel={triggerData.lockedModel}
      lockedModelLabel={triggerData.lockedModelLabel}
      agentLabel={triggerData.agentLabel}
      triggerLabel={triggerData.triggerLabel}
      currentModel={triggerData.currentModel}
      currentModelLabel={triggerData.currentModelLabel}
      currentEffort={triggerData.currentEffort}
      fastActive={triggerData.fastActive}
      fastUnconfirmed={triggerData.fastUnconfirmed}
      aria-haspopup="dialog"
      aria-expanded={false}
      onMouseEnter={preload}
      onFocus={preload}
      onClick={() => setMenuState({ open: true, keyboardNav: false })}
    />
  );

  if (menuState === null) return closedTrigger;

  return (
    <ErrorBoundary
      variant="inline"
      onError={() => {
        LazyAgentRoutePickerMenu.reset();
        setMenuState(null);
      }}
      fallback={() => closedTrigger}
    >
      <Suspense fallback={closedTrigger}>
        <LazyAgentRoutePickerMenu
          {...props}
          initialOpen={menuState.open}
          initialKeyboardNavActive={menuState.keyboardNav}
        />
      </Suspense>
    </ErrorBoundary>
  );
};
