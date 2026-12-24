import { useTranslation } from 'react-i18next';

import type { SessionSpeed, VibeAgentBrief } from '../../context/ApiContext';
import {
  useActionShortcutLabel,
  useActionShortcuts,
} from '../../lib/actionShortcuts';
import {
  useRememberedEffortMenus,
  useRememberedFastModel,
  useRememberedModelLabel,
  type FastModelState,
} from '../../lib/modelLabelMemory';
import { displayEffortForMenu } from '../../lib/effortOptions';
import { agentDisplayLabel, isConfiguredAssistantId } from '@/lib/agentBackends';

export const deriveFastToggleState = (speed: SessionSpeed, fastState: FastModelState) => {
  const fastOn = speed === 'fast';
  const fastOffered = fastState === 'offered';
  return { fastOn, fastOffered, fastActive: fastOn && fastOffered, fastUnconfirmed: fastOn && fastState === 'unconfirmed' };
};

// The route fields the picker reads. A subset of WorkbenchSession (chat) and of
// WorkbenchSessionCreate (the create flow), so both can pass their object directly.
export interface AgentRouteValue {
  agent_backend?: string | null;
  agent_name?: string | null;
  agent_display_name?: string | null;
  agent_id?: string | null;
  agent_variant?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
}

// The patch onChange emits. agent_variant tracks the backend so a session can
// resume its native thread (the native-session map is keyed by agent_variant).
export interface AgentRoutePatch extends AgentRouteValue {
  agent_variant?: string | null;
}

export interface AgentRoutePickerProps {
  value: AgentRouteValue;
  agents: VibeAgentBrief[];
  /** Applied by the OWNER, synchronously. An owner whose write is async applies
   *  the pick to its own state first and persists behind it (see `saving`) —
   *  the picker holds no selection of its own, so anything it waits for is a
   *  highlight the user watches lag behind their click. */
  onChange: (patch: AgentRoutePatch) => void;
  /** Optional backend allow-list for existing sessions whose backend is pinned. */
  allowedBackends?: string[];
  /** Trigger label when no agent is selected — the create flow shows "默认 · …". */
  defaultLabel?: string;
  /** Concrete route to display while `value` is inheriting a project/global default. */
  defaultRoute?: AgentRouteValue;
  /** True when the displayed route is inherited, not persisted on this session/project yet. */
  isDefaultRoute?: boolean;
  /** An owner-side write is in flight — shown as a spinner on the trigger. The
   *  menu stays live: the local state already moved, so further picks queue
   *  behind it instead of being locked out until the request lands. */
  saving?: boolean;
  disabled?: boolean;
  align?: 'start' | 'end';
  /** Override the trigger width (chat caps at 62%; the create surfaces go full width). */
  triggerClassName?: string;
  /** ``columns`` (default): the bordered trigger and the three-column cascade.
   *  ``compact``: a borderless trigger and a model-first menu for the chat
   *  composer — models and efforts up front, the Agent one level down — shown as
   *  a popover on desktop and a bottom sheet on phones. */
  presentation?: 'columns' | 'compact';
  /** Make the popover a modal layer — required when nested in a modal Dialog (the
   *  new-session sheet) so its content isn't aria-hidden/inert by the dialog. */
  modal?: boolean;
  /** Called before navigating to /agents — the create sheet uses it to close
   *  itself so the destination isn't left behind a focus-trapped modal. The
   *  Model Hub exit does not call it: Settings opens over this surface, and a
   *  host suspends under it with its draft intact, as it does for any visit. */
  onNavigateAway?: () => void;
  /** The route's processing tier (compact only, docs/plans/fast-mode.md). With
   *  ``onSpeedChange`` the menu offers the Fast toggle beside the effort, and the
   *  closed trigger marks a route that runs fast. Applied by the owner, like
   *  ``onChange``. */
  speed?: SessionSpeed;
  onSpeedChange?: (speed: SessionSpeed) => void;
  /** The Agent is fixed and not the user's to see (a Bot's conversation, where the
   *  Agent is internal to the Bot, docs/plans/bots.md D1): the trigger shows the
   *  model and effort alone, and the menu has no Agent level at all, so only the
   *  model, effort, and speed move. */
  agentLocked?: boolean;
  /** Enable the conversation-level switch-model keyboard shortcut and display
   *  its active key label in the trigger tooltip (compact conversation composers). */
  shortcutEnabled?: boolean;
  /** Return keyboard focus to the chat composer after committing (Enter) or
   *  cancelling (Escape) the compact picker via keyboard. */
  onReturnFocus?: () => void;
}

export function useAgentRouteTriggerData({
  value,
  agents,
  defaultLabel,
  defaultRoute,
  isDefaultRoute,
  disabled,
  presentation = 'columns',
  speed = null,
  onSpeedChange,
  agentLocked = false,
  shortcutEnabled = false,
  open = false,
}: Pick<
  AgentRoutePickerProps,
  | 'value'
  | 'agents'
  | 'defaultLabel'
  | 'defaultRoute'
  | 'isDefaultRoute'
  | 'disabled'
  | 'presentation'
  | 'speed'
  | 'onSpeedChange'
  | 'agentLocked'
  | 'shortcutEnabled'
> & { open?: boolean }) {
  const { t } = useTranslation();
  const { switchModel: switchModelShortcut } = useActionShortcuts();
  const switchModelShortcutLabel = useActionShortcutLabel(switchModelShortcut);
  const compact = presentation === 'compact';
  const showSwitchModelShortcutHint = compact && Boolean(shortcutEnabled) && !disabled;

  const hasExplicitRoute = Boolean(value.agent_name || value.agent_backend);
  const routeIsDefault = isDefaultRoute ?? !hasExplicitRoute;
  const displayValue = routeIsDefault ? (defaultRoute ?? value) : value;
  const displayedAgent = displayValue.agent_name
    ? agents.find((agent) => agent.name === displayValue.agent_name) || null
    : null;

  const backend = displayValue.agent_backend || displayedAgent?.backend || '';
  const currentAgent = displayValue.agent_name;
  const currentModel = displayValue.model;
  const currentEffort = displayValue.reasoning_effort;
  const currentModelLabel = useRememberedModelLabel(backend, currentModel) ?? currentModel;
  const fastControls = compact && Boolean(onSpeedChange);
  const effectiveModel = currentModel || displayedAgent?.model || null;
  const rememberedEffortMenus = useRememberedEffortMenus(
    backend,
    Boolean(backend && effectiveModel && currentEffort),
  );
  const displayedEffort = displayEffortForMenu(currentEffort, effectiveModel, rememberedEffortMenus);
  const fastState = useRememberedFastModel(backend, effectiveModel, fastControls && (speed === 'fast' || open));
  const { fastOn, fastOffered, fastActive: rawFastActive, fastUnconfirmed: rawFastUnconfirmed } =
    deriveFastToggleState(speed, fastState);
  const fastActive = fastControls && rawFastActive;
  const fastUnconfirmed = fastControls && rawFastUnconfirmed;
  const lockedModel = agentLocked ? effectiveModel : null;
  const lockedModelLabel = useRememberedModelLabel(backend, lockedModel) ?? lockedModel;
  const snapshotAgentLabel = displayValue.agent_display_name?.trim() || null;
  const displayedAgentIsArchivedDirectConfigured = Boolean(
    displayedAgent?.archived && (
      isConfiguredAssistantId(displayedAgent.name)
      || isConfiguredAssistantId(displayedAgent.id)
    ),
  );
  const currentAgentLabel = displayedAgent
    ? displayedAgentIsArchivedDirectConfigured
      ? snapshotAgentLabel && !isConfiguredAssistantId(snapshotAgentLabel)
        ? snapshotAgentLabel
        : t('common.removedAssistant')
      : agentDisplayLabel(displayedAgent, t('common.removedAssistant'))
    : snapshotAgentLabel && !isConfiguredAssistantId(snapshotAgentLabel)
      ? snapshotAgentLabel
      : currentAgent && !isConfiguredAssistantId(currentAgent)
        ? currentAgent
        : isConfiguredAssistantId(currentAgent)
          ? t('common.removedAssistant')
          : null;
  const triggerLabel = (routeIsDefault && defaultLabel) || currentAgentLabel || defaultLabel || t('chat.pickAgent');
  const agentLabel = currentAgentLabel || defaultLabel || t('chat.pickAgent');
  const compactRawModelId = agentLocked
    ? (lockedModel && lockedModelLabel !== lockedModel ? lockedModel : null)
    : (currentModel && currentModelLabel !== currentModel ? currentModel : null);
  const triggerTitle = showSwitchModelShortcutHint
    ? (
        compactRawModelId
          ? t('chat.picker.switchShortcutHintWithModel', { model: compactRawModelId, shortcut: switchModelShortcutLabel })
          : t('chat.picker.switchShortcutHint', { shortcut: switchModelShortcutLabel })
      )
    : undefined;

  return {
    switchModelShortcut,
    compact,
    showSwitchModelShortcutHint,
    routeIsDefault,
    displayValue,
    displayedAgent,
    displayedAgentIsArchivedDirectConfigured,
    backend,
    currentAgent,
    currentModel,
    currentEffort,
    displayedEffort,
    currentModelLabel,
    fastControls,
    fastOn,
    effectiveModel,
    fastState,
    fastOffered,
    fastActive,
    fastUnconfirmed,
    lockedModel,
    lockedModelLabel,
    triggerLabel,
    agentLabel,
    triggerTitle,
  };
}
