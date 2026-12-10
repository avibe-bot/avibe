import { useCallback, useContext, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { Check, ChevronDown, ChevronLeft, ChevronRight, Loader2, Plus, Search, Sparkles, TriangleAlert, X } from 'lucide-react';
import clsx from 'clsx';

import { useApi } from '../../context/ApiContext';
import type { SessionSpeed, VibeAgentBrief } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { ToastContext } from '../../context/ToastContext';
import { isSelectableAgent, liveBotAgentNames } from '../../lib/bots';
import {
  actionShortcutMatches,
  isPlainEscape,
  useActionShortcutLabel,
  useActionShortcuts,
} from '../../lib/actionShortcuts';
import { isComposingKey } from '../../lib/imeComposition';
import type { EffortMenu, FamilySelections, ModelCandidate } from '../settings/models/types';
import {
  hubCatalogModels,
  loadBackendModelsWithRefresh,
  modelOptionLabel,
  resolveFamilySelection,
  supersedesHubAnswer,
  type BackendModels,
} from '../../lib/backendModels';
import { useAddModelDialog } from '../../lib/useAddModelDialog';
import { isEffortSupported, refusedSavedEffort, resolveEffortOptions } from '../../lib/effortOptions';
import { useSourceNames } from '../../lib/useSourceNames';
import {
  rememberFastModels,
  rememberModelLabels,
  useRememberedFastModel,
  useRememberedModelLabel,
} from '../../lib/modelLabelMemory';
import { useRouteSurfaceActive, useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { ResponsiveMenu } from '../ui/responsive-menu';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { BackendAvatar } from '../visual/BackendIcon';
import { agentDisplayLabel, backendDisplayLabel, isConfiguredAssistantId } from '@/lib/agentBackends';
import { isConversationShortcutBlocked } from './chatShortcuts';
import { NewModelsLine, NewModelsOpened } from './VibeyNewModelsHint';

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

interface AgentRoutePickerProps {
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

type ReasoningOption = { value: string; label: string };

const EMPTY_REASONING_OPTIONS: Record<string, ReasoningOption[]> = {};

/** Printable characters accepted by direct type-to-filter in the compact model picker. */
const isDirectFilterChar = (event: React.KeyboardEvent, hasQuery: boolean): boolean => {
  if (event.ctrlKey || event.metaKey || event.altKey) return false;
  if (event.key.length !== 1) return false;
  if (event.key === ' ') return hasQuery;
  return /^[\p{L}\p{N}._/:+-]$/u.test(event.key);
};

// ui/design: settings/direct-messages/expanded — one cyan-ringed trigger showing `[backend] agent · model ·
// effort` that opens a three-column cascading menu (Agent → Model → Effort).
// Picking an agent seeds model/effort from its defaults; the model column is
// fetched lazily per backend. CONTROLLED so it serves both the chat header
// (value=session, onChange patches the session) and the create surfaces
// (value=draft route, onChange updates the draft) — one source of truth. On
// phones the three columns stack into one scrollable list.
export const AgentRoutePicker: React.FC<AgentRoutePickerProps> = ({
  value,
  agents,
  onChange,
  allowedBackends,
  defaultLabel,
  defaultRoute,
  isDefaultRoute,
  saving,
  disabled,
  align = 'end',
  triggerClassName,
  presentation = 'columns',
  modal,
  onNavigateAway,
  speed = null,
  onSpeedChange,
  agentLocked = false,
  shortcutEnabled = false,
  onReturnFocus,
}) => {
  const { t } = useTranslation();
  const { switchModel: switchModelShortcut } = useActionShortcuts();
  const switchModelShortcutLabel = useActionShortcutLabel(switchModelShortcut);
  const api = useApi();
  const authorization = useInstanceAuthorization();
  const toast = useContext(ToastContext);
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const compact = presentation === 'compact';
  const showSwitchModelShortcutHint = compact && shortcutEnabled && !disabled;
  // The compact menu's Agent list is a second page, not a column.
  const [agentPage, setAgentPage] = useState(false);
  // Compact keyboard navigation stages model + effort until Enter commits or
  // Escape discards without writing.
  const [draftModel, setDraftModel] = useState<string | undefined>(undefined);
  const [draftEffort, setDraftEffort] = useState<string | null | undefined>(undefined);
  const [keyboardNavActive, setKeyboardNavActive] = useState(false);
  const pickerSurfaceRef = useRef<HTMLDivElement | null>(null);
  const modelItemRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const returnFocusToComposerRef = useRef(false);
  const [modelsByBackend, setModelsByBackend] = useState<Record<string, string[]>>({});
  const [modelLabelsByBackend, setModelLabelsByBackend] = useState<Record<string, Record<string, string>>>({});
  const [reasoningByBackend, setReasoningByBackend] = useState<
    Record<string, Record<string, ReasoningOption[]>>
  >({});
  // Per backend, per model: what routing would do with its efforts now (Model
  // Hub's `effort_menu`), for the column's "not on: <Source>" hints and a saved
  // effort it refuses everywhere.
  const [effortMenusByBackend, setEffortMenusByBackend] = useState<
    Record<string, Record<string, EffortMenu>>
  >({});
  const [familySelectionsByBackend, setFamilySelectionsByBackend] = useState<
    Record<string, FamilySelections>
  >({});
  const [catalogSourceByBackend, setCatalogSourceByBackend] = useState<
    Record<string, BackendModels['catalogSource']>
  >({});
  const loadedModelBackendsRef = useRef<Set<string>>(new Set());
  // Backends whose catalog Model Hub answered: their effort menus are read on
  // every open, even after one open fell back to the native list.
  const hubBackendsRef = useRef<Set<string>>(new Set());
  // Backends whose catalog came from a Direct custom-assistant trial: re-read
  // on every open, and preserve the last authoritative answer across unread failures.
  const directTrialBackendsRef = useRef<Set<string>>(new Set());
  const surfaceActive = useRouteSurfaceActive();
  const [loadingModels, setLoadingModels] = useState(false);
  // Free-text filter for the model column — long backends (OpenCode) list dozens.
  const [modelQuery, setModelQuery] = useState('');
  // Vibey-only quiet hint for newly listed first-party provider models (ui/design: models/new-models-hint/one).
  const [hintCandidates, setHintCandidates] = useState<ModelCandidate[]>([]);
  const [hintExpanded, setHintExpanded] = useState(false);
  const [addingHintId, setAddingHintId] = useState<string | null>(null);
  const hintViewedForOpenRef = useRef(false);
  const hintEpochRef = useRef(0);
  const routePickSeqRef = useRef(0);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const hasExplicitRoute = Boolean(value.agent_name || value.agent_backend);
  const routeIsDefault = isDefaultRoute ?? !hasExplicitRoute;
  const displayValue = routeIsDefault ? (defaultRoute ?? value) : value;
  const displayedAgent = displayValue.agent_name
    ? agents.find((agent) => agent.name === displayValue.agent_name) || null
    : null;

  // Emit the pick straight to the owner: an owner with an async write applies it
  // locally and queues the request, so ordering is settled where the state lives
  // (an Agent pick carries that Agent's default model/effort, and an earlier
  // request landing last would undo a newer model pick). Blocking here would
  // only delay the highlight — and lock out the very next click.
  const applyPatch = useCallback(
    (changes: AgentRoutePatch) => {
      routePickSeqRef.current += 1;
      // Picking a model/effort on an INHERITED route must persist the whole
      // displayed route, not just the changed field: otherwise the owner stores
      // a bare model against no Agent at all.
      const patchPinsDisplayedDefault =
        routeIsDefault &&
        Boolean(displayValue.agent_name || displayValue.agent_backend) &&
        !('agent_name' in changes) &&
        !('agent_backend' in changes) &&
        !('agent_id' in changes) &&
        !('agent_variant' in changes);
      onChange(
        patchPinsDisplayedDefault
          ? {
              agent_name: displayValue.agent_name ?? null,
              agent_id: displayValue.agent_id ?? null,
              agent_backend: displayedAgent?.backend ?? displayValue.agent_backend ?? null,
              agent_variant: displayValue.agent_variant ?? displayedAgent?.backend ?? displayValue.agent_backend ?? null,
              model: displayValue.model ?? null,
              reasoning_effort: displayValue.reasoning_effort ?? null,
              ...changes,
            }
          : changes,
      );
    },
    [displayValue, displayedAgent, onChange, routeIsDefault],
  );

  const backend = displayValue.agent_backend || displayedAgent?.backend || '';
  const currentAgent = displayValue.agent_name;
  const currentModel = displayValue.model;
  const backendOffersModels = displayedAgent?.backend_capabilities?.offers_models !== false;
  const backendCanResume = displayedAgent?.backend_capabilities?.can_resume !== false;
  const currentEffort = displayValue.reasoning_effort;
  const familySelections = familySelectionsByBackend[backend];
  const displayedCurrent = useMemo(
    () => resolveFamilySelection(familySelections, currentModel, currentEffort),
    [familySelections, currentModel, currentEffort],
  );
  const displayedCurrentModel = displayedCurrent.model;
  const displayedCurrentEffort = displayedCurrent.effort;
  const currentModelAliased = displayedCurrent.aliased;
  // The closed trigger names the model as the menu does, from labels remembered
  // across pickers and loads; the raw id stays one hover away.
  const rememberedCurrentModelLabel = useRememberedModelLabel(backend, displayedCurrentModel);
  const currentModelLabel = currentModelAliased && displayedCurrentModel
    ? modelOptionLabel(displayedCurrentModel, modelLabelsByBackend[backend])
    : (rememberedCurrentModelLabel ?? displayedCurrentModel);
  // Fast mode is the route's to ask for and the response's to confirm. The toggle
  // works wherever the model's hop is asked for the fast tier, confirmed or not;
  // the mark says which: a filled bolt where the last fast response ran fast, a
  // hollow one where it did not confirm it. A model without the tier keeps the
  // choice for the next model that has it.
  const fastControls = compact && Boolean(onSpeedChange);
  const fastOn = speed === 'fast';
  // The model a turn runs on: the route's own, else its Agent's default, which a
  // Session that materialized its Agent at the first turn keeps without copying.
  const effectiveModel = currentModel || displayedAgent?.model || null;
  const displayedEffective = useMemo(
    () => resolveFamilySelection(familySelections, effectiveModel, currentEffort),
    [familySelections, effectiveModel, currentEffort],
  );
  const displayedEffectiveModel = displayedEffective.model;
  const fastState = useRememberedFastModel(backend, displayedEffectiveModel, fastControls && (fastOn || open));
  const fastOffered = fastState === 'offered';
  const fastActive = fastControls && fastOn && fastOffered;
  const fastUnconfirmed = fastControls && fastOn && fastState === 'unconfirmed';
  // A locked Agent's trigger leads with the model a turn runs on: the route's own,
  // else its Agent's default.
  const lockedModel = agentLocked ? effectiveModel : null;
  const displayedLocked = resolveFamilySelection(familySelections, lockedModel, currentEffort);
  const displayedLockedModel = displayedLocked.model;
  const displayedTriggerEffort = agentLocked && !currentModel && displayedLocked.aliased
    ? displayedLocked.effort
    : displayedCurrentEffort;
  const rememberedLockedModelLabel = useRememberedModelLabel(backend, displayedLockedModel);
  const lockedModelLabel = displayedLocked.aliased && displayedLockedModel
    ? modelOptionLabel(displayedLockedModel, modelLabelsByBackend[backend])
    : (rememberedLockedModelLabel ?? displayedLockedModel);
  const snapshotAgentLabel = displayValue.agent_display_name?.trim() || null;
  // Only a direct configured-assistant archived row yields to the Session's binding snapshot
  // (or localized removed when no snapshot exists). A named custom Agent backed by a
  // configured assistant keeps its own archived `display_name`.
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

  const allowedBackendSet = useMemo(
    () => new Set((allowedBackends ?? []).map((item) => item.trim()).filter(Boolean)),
    [allowedBackends],
  );
  // Only selectable Agents are offered: a Bot's Agent never is (docs/plans/bots.md D1),
  // though a route already on one still shows it as its current value above.
  const { bots, listed: botsListed, canManage: canManageBots } = useBots();
  const botAgents = useMemo(
    () => liveBotAgentNames({ bots, listed: botsListed, canManage: canManageBots }),
    [bots, botsListed, canManageBots],
  );
  const visibleAgents = useMemo(
    () => agents.filter(
      (agent) => isSelectableAgent(agent, botAgents)
        && (allowedBackendSet.size === 0 || allowedBackendSet.has(agent.backend)),
    ),
    [agents, allowedBackendSet, botAgents],
  );

  useEffect(() => {
    const clearOpenCodeModels = () => {
      loadedModelBackendsRef.current.delete('opencode');
      setModelsByBackend((prev) => {
        if (!prev.opencode) return prev;
        const next = { ...prev };
        delete next.opencode;
        return next;
      });
      setModelLabelsByBackend((prev) => {
        if (!prev.opencode) return prev;
        const next = { ...prev };
        delete next.opencode;
        return next;
      });
      setFamilySelectionsByBackend((prev) => {
        if (!prev.opencode) return prev;
        const next = { ...prev };
        delete next.opencode;
        return next;
      });
    };
    window.addEventListener('avibe:opencode-model-options-changed', clearOpenCodeModels);
    return () => {
      window.removeEventListener('avibe:opencode-model-options-changed', clearOpenCodeModels);
    };
  }, []);

  // Settings covers this surface while it is open, and the Model Hub there may
  // change any backend's list, even which catalog supplies it. Nothing read
  // before the visit survives it: the return shows loading until a new read
  // lands, never a row the backend may no longer offer.
  useEffect(() => {
    if (surfaceActive) return;
    loadedModelBackendsRef.current.clear();
    hubBackendsRef.current.clear();
    directTrialBackendsRef.current.clear();
    setModelsByBackend({});
    setModelLabelsByBackend({});
    setReasoningByBackend({});
    setEffortMenusByBackend({});
    setFamilySelectionsByBackend({});
    setCatalogSourceByBackend({});
  }, [surfaceActive]);

  const grouped = useMemo(() => {
    const groups: Record<string, VibeAgentBrief[]> = {};
    for (const agent of visibleAgents) {
      (groups[agent.backend] ||= []).push(agent);
    }
    return groups;
  }, [visibleAgents]);

  // Fetch the active backend's model list the first time the menu opens for it;
  // cached per backend so toggling agents doesn't refetch. A menu left open
  // under Settings reads again as it is uncovered. A Hub catalog is read again on
  // every open: its effort menu follows capability evidence, which any turn can
  // change, and the read is the persisted catalog, which starts no CLI. The last
  // answer shows until the new one lands, and its efforts and models (a model
  // choice keeps or clears the effort) are held while the read is in flight
  // (`readHubBackendModels`).
  useEffect(() => {
    const loadedBackends = loadedModelBackendsRef.current;
    if (!open || !surfaceActive || !backend || !backendOffersModels || loadedBackends.has(backend)) return;
    loadedBackends.add(backend);
    let reloadOnNextOpen = true;
    setLoadingModels(true);
    const cancel = loadBackendModelsWithRefresh(
      api,
      backend,
      (result) => {
        const { models, modelLabels, reasoningOptions, effortMenus, familySelections: nextFamilySelections, catalogRefreshPending, catalogSource } = result;
        const knownHub = hubBackendsRef.current.has(backend);
        const knownDirectTrial = directTrialBackendsRef.current.has(backend);
        // A Hub or direct trial answer marks its backend; a confirmed non-trial Direct
        // answer clears both; an unread failure (`hubUnread`) preserves the last known kind.
        if (effortMenus !== undefined) {
          hubBackendsRef.current.add(backend);
          directTrialBackendsRef.current.delete(backend);
        } else if (catalogSource === 'assistant_trial') {
          directTrialBackendsRef.current.add(backend);
          hubBackendsRef.current.delete(backend);
        } else if (!result.hubUnread) {
          hubBackendsRef.current.delete(backend);
          directTrialBackendsRef.current.delete(backend);
        }
        reloadOnNextOpen = Boolean(catalogRefreshPending)
          || hubBackendsRef.current.has(backend)
          || directTrialBackendsRef.current.has(backend);
        setLoadingModels(false);
        // A transient failure returns the native fallback: the last Hub or trial answer stands.
        if (!supersedesHubAnswer(result, knownHub || knownDirectTrial)) return;
        setReasoningByBackend((prev) => ({ ...prev, [backend]: reasoningOptions ?? {} }));
        setEffortMenusByBackend((prev) => ({ ...prev, [backend]: effortMenus ?? {} }));
        setFamilySelectionsByBackend((prev) => ({ ...prev, [backend]: nextFamilySelections ?? {} }));
        setCatalogSourceByBackend((prev) => ({ ...prev, [backend]: catalogSource }));
        setModelsByBackend((prev) => ({ ...prev, [backend]: models }));
        setModelLabelsByBackend((prev) => ({ ...prev, [backend]: modelLabels ?? {} }));
        // Closed pickers anywhere name their model from this answer.
        rememberModelLabels(backend, modelLabels ?? {});
        // An unread Hub says nothing about which models run fast.
        if (!result.hubUnread) {
          rememberFastModels(backend, { offered: result.fastModels ?? [], unconfirmed: result.fastUnconfirmed ?? [] });
        }
      },
      () => {
        loadedBackends.delete(backend);
        if (!directTrialBackendsRef.current.has(backend)) {
          setModelsByBackend((prev) => ({ ...prev, [backend]: [] }));
          setCatalogSourceByBackend((prev) => {
            if (!Object.prototype.hasOwnProperty.call(prev, backend)) return prev;
            const next = { ...prev };
            delete next[backend];
            return next;
          });
          // No catalog to consult: the backend's own ladder, as for any unknown model.
          setReasoningByBackend((prev) => ({ ...prev, [backend]: prev[backend] ?? {} }));
        }
        setLoadingModels(false);
      },
    );
    return () => {
      cancel();
      setLoadingModels(false);
      if (reloadOnNextOpen) loadedBackends.delete(backend);
    };
  }, [open, surfaceActive, backend, backendOffersModels, api]);

  // Start each open (and every backend switch) from the full, unfiltered list.
  useEffect(() => {
    setModelQuery('');
    setDraftModel(undefined);
    setDraftEffort(undefined);
    if (!open) setKeyboardNavActive(false);
  }, [backend, open]);

  const models = modelsByBackend[backend] ?? [];
  const modelLabels = modelLabelsByBackend[backend] ?? {};
  const backendReasoning = reasoningByBackend[backend] ?? EMPTY_REASONING_OPTIONS;
  const isDirectTrialCatalog = catalogSourceByBackend[backend] === 'assistant_trial';
  const assistantOwnedModel = !backendOffersModels || (isDirectTrialCatalog && models.length === 0);
  // Efforts and stale-choice checks are catalog answers too. Until this
  // backend's read has answered (first open, or the read after a Settings visit
  // dropped the last one), the fallback ladder could offer an effort the
  // current model rejects, so the column waits with the model column instead.
  const catalogAnswered = Object.prototype.hasOwnProperty.call(reasoningByBackend, backend);
  // A route already pointing at a model the current routeable menu no longer
  // offers (e.g. a retained Model Hub model with routeable=false) keeps its
  // current choice visible as the active row to change, never silently replaced
  // and never re-offered once switched away.
  const selectedModel = agentLocked ? effectiveModel : currentModel;
  const displayedSelectedModel = agentLocked ? displayedEffectiveModel : displayedCurrentModel;
  const staleSelectedModel =
    catalogAnswered
    && !assistantOwnedModel
    && Boolean(selectedModel)
    && !models.includes(displayedSelectedModel!)
      ? selectedModel!
      : null;
  // Show the search field only when the list is long enough to warrant it, so
  // claude/codex (a handful of models) stay uncluttered.
  const showModelSearch = models.length > 8;
  const trimmedQuery = modelQuery.trim().toLowerCase();
  const showStaleSelectedModel = Boolean(
    staleSelectedModel
    && (
      !trimmedQuery
      || staleSelectedModel.toLowerCase().includes(trimmedQuery)
      || modelOptionLabel(staleSelectedModel, modelLabels).toLowerCase().includes(trimmedQuery)
    ),
  );
  const filteredModels = trimmedQuery
    ? models.filter(
        (m) =>
          m.toLowerCase().includes(trimmedQuery) ||
          modelOptionLabel(m, modelLabels).toLowerCase().includes(trimmedQuery),
      )
    : models;
  const resolvedHighlightedModel = useMemo(() => {
    if (!open || !compact || filteredModels.length === 0) return null;
    if (draftModel !== undefined && filteredModels.includes(draftModel)) return draftModel;
    if (displayedCurrentModel && filteredModels.includes(displayedCurrentModel)) return displayedCurrentModel;
    if (displayedEffectiveModel && filteredModels.includes(displayedEffectiveModel)) return displayedEffectiveModel;
    return filteredModels[0] ?? null;
  }, [compact, displayedCurrentModel, displayedEffectiveModel, draftModel, filteredModels, open]);
  // In compact keyboard navigation, effort options and hints follow the
  // highlighted model (or hide cleanly when a filter matches zero models).
  const previewModel = compact && open && !agentPage && keyboardNavActive
    ? resolvedHighlightedModel
    : displayedCurrentModel;
  // For a direct assistant_trial catalog, resolve efforts against the inherited
  // Agent model when the session has no explicit model override (including locked
  // Bot routes), while keeping empty options when neither supplies a model.
  const effortLookupModel = isDirectTrialCatalog ? (previewModel ?? displayedEffectiveModel) : previewModel;
  const effortOptions = useMemo(
    () => (
      catalogAnswered
      && !assistantOwnedModel
      && (!isDirectTrialCatalog || Object.prototype.hasOwnProperty.call(backendReasoning, effortLookupModel ?? ''))
      && !(compact && open && !agentPage && keyboardNavActive && resolvedHighlightedModel === null)
        ? resolveEffortOptions(backend, effortLookupModel, backendReasoning)
        : []
    ),
    [agentPage, assistantOwnedModel, backend, backendReasoning, catalogAnswered, compact, effortLookupModel, isDirectTrialCatalog, keyboardNavActive, open, resolvedHighlightedModel],
  );
  const effortMenus = effortMenusByBackend[backend];
  const effortNotOn = (previewModel && effortMenus?.[previewModel]?.not_on) || null;
  // Routing now refuses the saved effort on every hop: it is out of the menu, but
  // the route still sends it, so it shows as itself and says so.
  const refusedEffort = catalogAnswered && previewModel === displayedCurrentModel && draftEffort === undefined
    ? refusedSavedEffort(displayedCurrentEffort, displayedCurrentModel, effortMenus)
    : null;
  const rawPreviewEffort = draftEffort !== undefined ? draftEffort : (displayedCurrentEffort ?? null);
  const previewEffort = useMemo(() => {
    if (!compact || !open || agentPage || !keyboardNavActive) return displayedCurrentEffort ?? null;
    if (resolvedHighlightedModel === null) return null;
    if (rawPreviewEffort === null) return null;
    if (refusedEffort !== null && rawPreviewEffort === refusedEffort) return rawPreviewEffort;
    if (!catalogAnswered) return rawPreviewEffort;
    return isEffortSupported(backend, resolvedHighlightedModel, rawPreviewEffort, backendReasoning)
      ? rawPreviewEffort
      : null;
  }, [agentPage, backend, backendReasoning, catalogAnswered, compact, displayedCurrentEffort, keyboardNavActive, open, rawPreviewEffort, refusedEffort, resolvedHighlightedModel]);
  // The layout and the column read one answer, so a refused-only column keeps its place.
  const showEffortColumn = effortOptions.length > 0 || refusedEffort !== null;
  // Names only when an effort needs one; a role that cannot read Sources gets the
  // hint without them.
  const sourceNames = useSourceNames(
    open && effortNotOn !== null && Object.keys(effortNotOn).length > 0,
    surfaceActive,
    authorization.instanceRole ?? 'none',
  );
  const notOnLabel = (effort: string): string | null => {
    // Efforts are free-form strings: only the map's own entry for this one counts,
    // never one inherited from Object.prototype (an effort named "constructor").
    const ids = effortNotOn && Object.prototype.hasOwnProperty.call(effortNotOn, effort) ? effortNotOn[effort] : null;
    if (!Array.isArray(ids) || ids.length === 0) return null;
    if (!sourceNames) return t('chat.picker.effortNotOnSome');
    return t('chat.picker.effortNotOn', { sources: ids.map((id) => sourceNames[id] ?? id).join(', ') });
  };

  // One set of picks for both presentations, so the compact menu cannot drift
  // from the cascade on what a click writes.
  const pickDefault = () =>
    applyPatch({
      agent_name: null,
      agent_id: null,
      agent_backend: null,
      agent_variant: null,
      model: null,
      reasoning_effort: null,
    });
  const pickAgent = (agent: VibeAgentBrief) =>
    applyPatch({
      agent_name: agent.name,
      agent_id: agent.id,
      agent_backend: agent.backend,
      agent_variant: agent.backend,
      // Explicit null (not undefined) so switching to an agent with
      // no default model/effort clears the previous override.
      model: agent.model ?? null,
      reasoning_effort: agent.reasoning_effort ?? null,
    });
  const pickModel = (model: string, reasoning = backendReasoning) => {
    // Clicking the projected family row of an already-saved exact member keeps
    // the saved exact selection intact instead of silently rewriting it.
    if (currentModelAliased && model === displayedCurrentModel) return;
    const patch: AgentRoutePatch = { model };
    // Switching to a model whose effort set no longer includes
    // the current effort: clear it in the same patch so the displayed
    // route matches what dispatches. Choosing the current model
    // again changes nothing, a refused saved effort included.
    if (model !== displayedCurrentModel && !isEffortSupported(backend, model, currentEffort, reasoning)) {
      patch.reasoning_effort = null;
    }
    applyPatch(patch);
  };
  const pickEffort = (effort: string | null) => {
    if (currentModelAliased) {
      if (effort === displayedCurrentEffort) return;
      applyPatch({ model: displayedCurrentModel, reasoning_effort: effort });
      return;
    }
    applyPatch({ reasoning_effort: effort });
  };
  // Added in place, the new model is the one picked when routeable; the next
  // open reads the list again, as every Hub open does.
  const addModel = useAddModelDialog(backend, open, (model, catalog) => {
    loadedModelBackendsRef.current.delete(backend);
    // The list the add left is the catalog now: the new model's efforts decide
    // whether the current effort survives the pick.
    if (catalog) {
      setModelsByBackend((prev) => ({ ...prev, [backend]: catalog.models }));
      setModelLabelsByBackend((prev) => ({ ...prev, [backend]: catalog.modelLabels ?? {} }));
      setReasoningByBackend((prev) => ({ ...prev, [backend]: catalog.reasoningOptions ?? {} }));
      setEffortMenusByBackend((prev) => ({ ...prev, [backend]: catalog.effortMenus ?? {} }));
      setFamilySelectionsByBackend((prev) => ({ ...prev, [backend]: catalog.familySelections ?? {} }));
    }
    if (model) pickModel(model, catalog?.reasoningOptions ?? backendReasoning);
  });
  const openNewAgent = () => {
    setOpen(false);
    onNavigateAway?.(); // close the create sheet before leaving, if any
    // Creating an agent needs the Definitions controls, so ask for
    // that tab explicitly instead of resuming the remembered one.
    navigate('/agents?tab=definitions');
  };
  const openAddModelExit = addModel.open
    ? () => {
        setOpen(false);
        addModel.open?.();
      }
    : null;

  const openRef = useRef(open);
  const backendRef = useRef(backend);
  const routeOriginRef = useRef({ agent: currentAgent ?? null, backend, model: currentModel ?? null });
  const backendReasoningRef = useRef(backendReasoning);
  const pickModelRef = useRef(pickModel);
  const visibleHintIdsRef = useRef<string[]>([]);

  // Reset the per-opening view guard only when the menu actually closes, so
  // browsing other Agents and returning to Vibey within one opening counts once.
  useEffect(() => {
    if (!open) hintViewedForOpenRef.current = false;
  }, [open]);

  const canHintVibey = open && surfaceActive && backend === 'vibey' && authorization.capabilities.can_manage_instance;
  useEffect(() => {
    if (!canHintVibey) return;
    let cancelled = false;
    const epoch = ++hintEpochRef.current;
    void import('../settings/models/vibeyModelHint')
      .then(({ loadVibeyNewModelHints }) => loadVibeyNewModelHints())
      .then((rows) => {
        if (cancelled || epoch !== hintEpochRef.current) return;
        setHintCandidates(rows);
        if (rows.length < 2) setHintExpanded(false);
      })
      .catch(() => {
        if (!cancelled && epoch === hintEpochRef.current) setHintCandidates([]);
      });
    return () => {
      cancelled = true;
      hintEpochRef.current += 1;
      setHintCandidates([]);
      setHintExpanded(false);
    };
  }, [canHintVibey]);

  const visibleHintCandidates = useMemo(
    () => hintCandidates.filter((candidate) => !models.includes(candidate.id)),
    [hintCandidates, models],
  );
  useEffect(() => {
    openRef.current = open;
    backendRef.current = backend;
    routeOriginRef.current = { agent: currentAgent ?? null, backend, model: currentModel ?? null };
    backendReasoningRef.current = backendReasoning;
    pickModelRef.current = pickModel;
    visibleHintIdsRef.current = visibleHintCandidates.map((candidate) => candidate.id);
  });
  const showNewModelsHint =
    backend === 'vibey' &&
    Boolean(openAddModelExit) &&
    !loadingModels &&
    trimmedQuery === '' &&
    visibleHintCandidates.length > 0;
  // Record one view per actual visible menu opening; the third opening stays
  // visible until closed, and the next read suppresses it on the server.
  const hintVisibleInMenu = open && surfaceActive && (!compact || !agentPage) && showNewModelsHint;
  useEffect(() => {
    if (!hintVisibleInMenu || hintViewedForOpenRef.current) return;
    hintViewedForOpenRef.current = true;
    const ids = visibleHintCandidates.map((candidate) => candidate.id);
    void api.updateHomePreferences?.({ vibey_hint_viewed: ids })?.catch(() => undefined);
  }, [api, hintVisibleInMenu, visibleHintCandidates]);

  const dismissNewModelsHint = () => {
    if (addingHintId !== null) return;
    const ids = visibleHintCandidates.map((candidate) => candidate.id);
    hintEpochRef.current += 1;
    setHintCandidates([]);
    setHintExpanded(false);
    if (ids.length > 0) {
      void api.updateHomePreferences?.({ vibey_hint_dismissed: ids })?.catch(() => undefined);
    }
  };

  const addHintedModel = (candidate: ModelCandidate) => {
    if (addingHintId !== null) return;
    const startSeq = routePickSeqRef.current;
    const startOrigin = { agent: currentAgent ?? null, backend, model: currentModel ?? null };
    const startEpoch = hintEpochRef.current;
    setAddingHintId(candidate.id);
    void (async () => {
      try {
        const { addVibeyHintedModel, refreshVibeyHintCandidates, SUPPLIERS_CHANGED_REASON } = await import(
          '../settings/models/vibeyModelHint'
        );
        const result = await addVibeyHintedModel(candidate);
        if (!mountedRef.current) return;
        if (!result.ok) {
          toast?.showToast(t(result.reason) as string, 'error');
          if (
            result.reason === SUPPLIERS_CHANGED_REASON &&
            openRef.current &&
            backendRef.current === 'vibey' &&
            hintEpochRef.current === startEpoch
          ) {
            const refreshed = await refreshVibeyHintCandidates(visibleHintIdsRef.current).catch(() => null);
            if (
              refreshed &&
              mountedRef.current &&
              openRef.current &&
              backendRef.current === 'vibey' &&
              hintEpochRef.current === startEpoch
            ) {
              setHintCandidates(refreshed);
              if (refreshed.length < 2) setHintExpanded(false);
            }
          }
          return;
        }
        const catalog = hubCatalogModels(result.agent, 'vibey');
        loadedModelBackendsRef.current.delete('vibey');
        if (catalog) {
          setModelsByBackend((prev) => ({ ...prev, vibey: catalog.models }));
          setModelLabelsByBackend((prev) => ({ ...prev, vibey: catalog.modelLabels ?? {} }));
          setReasoningByBackend((prev) => ({ ...prev, vibey: catalog.reasoningOptions ?? {} }));
          setEffortMenusByBackend((prev) => ({ ...prev, vibey: catalog.effortMenus ?? {} }));
          setFamilySelectionsByBackend((prev) => ({ ...prev, vibey: catalog.familySelections ?? {} }));
          rememberModelLabels('vibey', catalog.modelLabels ?? {});
          rememberFastModels('vibey', {
            offered: catalog.fastModels ?? [],
            unconfirmed: catalog.fastUnconfirmed ?? [],
          });
        }
        setHintCandidates((prev) => {
          const next = prev.filter((item) => item.id !== candidate.id);
          if (next.length < 2) setHintExpanded(false);
          return next;
        });
        // Only auto-select the newly added model if the user (or parent) has not
        // already moved to a newer route selection while the save was in flight.
        const currentOrigin = routeOriginRef.current;
        const routeUnchanged =
          routePickSeqRef.current === startSeq &&
          currentOrigin.backend === 'vibey' &&
          currentOrigin.agent === startOrigin.agent &&
          currentOrigin.model === startOrigin.model;
        const routeableAdded = !catalog || catalog.models.includes(candidate.id);
        if (routeUnchanged && routeableAdded) {
          pickModelRef.current(candidate.id, catalog?.reasoningOptions ?? backendReasoningRef.current);
        }
      } finally {
        if (mountedRef.current) setAddingHintId(null);
      }
    })();
  };
  const effortLabel = (effort: string) => t(`chat.picker.effortOptions.${effort}`, { defaultValue: effort });
  // No effort on the route is not "nothing": dispatch falls back to the Agent's own
  // effort, and only without one to the model's. The Default option says which, and
  // picking it clears the route's override back to exactly that.
  const inheritedEffort = displayedAgent?.reasoning_effort || null;
  const defaultEffortLabel = inheritedEffort
    ? t('chat.picker.effortDefaultNamed', { effort: effortLabel(inheritedEffort) })
    : t('chat.picker.effortDefault');
  const defaultEffortHint = t(inheritedEffort ? 'chat.picker.effortDefaultAgentHint' : 'chat.picker.effortDefaultHint');

  const closeCompactAndReturnFocus = useCallback(() => {
    returnFocusToComposerRef.current = true;
    setOpen(false);
    setAgentPage(false);
    setDraftModel(undefined);
    setDraftEffort(undefined);
    setKeyboardNavActive(false);
  }, []);

  // Conversation-level shortcut: open & focus the compact picker from anywhere
  // in the conversation, ignoring IME composition, active shortcut capture, and
  // modal overlays. Pressing it again while open cancels and returns focus.
  useRouteSurfaceWindowEvent('keydown', (event) => {
    if (!compact || !shortcutEnabled || disabled) return;
    if (event.defaultPrevented || event.repeat || isComposingKey(event)) return;
    if (!actionShortcutMatches(event, switchModelShortcut)) return;
    const target = event.target instanceof Element ? event.target : null;
    if (openRef.current) {
      if (isConversationShortcutBlocked(target, '[data-route-picker-content]')) return;
      event.preventDefault();
      event.stopPropagation();
      closeCompactAndReturnFocus();
      return;
    }
    if (
      isConversationShortcutBlocked(target)
      || Boolean(document.querySelector('[data-mention-picker]'))
    ) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    returnFocusToComposerRef.current = false;
    setAgentPage(false);
    setDraftModel(undefined);
    setDraftEffort(undefined);
    setKeyboardNavActive(true);
    setOpen(true);
  }, compact && Boolean(shortcutEnabled) && !disabled, true);

  useEffect(() => {
    if (!open || !compact || !keyboardNavActive || !resolvedHighlightedModel) return;
    modelItemRefs.current.get(resolvedHighlightedModel)?.scrollIntoView?.({ block: 'nearest' });
  }, [compact, keyboardNavActive, open, resolvedHighlightedModel]);

  const commitKeyboardSelection = () => {
    if (loadingModels || !resolvedHighlightedModel) return;
    const nextModel = resolvedHighlightedModel;
    const nextEffort = previewEffort;
    const modelChanged = displayedCurrentModel
      ? nextModel !== displayedCurrentModel
      : nextModel !== displayedEffectiveModel;
    const effortChanged = nextEffort !== (displayedCurrentEffort ?? null);
    if (modelChanged || effortChanged) {
      const patch: AgentRoutePatch = {};
      if (modelChanged) {
        patch.model = nextModel;
        const validEffort =
          nextEffort !== null && isEffortSupported(backend, nextModel, nextEffort, backendReasoning)
            ? nextEffort
            : null;
        if (validEffort !== (currentEffort ?? null)) {
          patch.reasoning_effort = validEffort;
        }
      } else {
        if (currentModelAliased && displayedCurrentModel) {
          patch.model = displayedCurrentModel;
        }
        patch.reasoning_effort = nextEffort;
      }
      applyPatch(patch);
    }
    closeCompactAndReturnFocus();
  };

  const handleCompactKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (isComposingKey(event)) return;
    if (isPlainEscape(event)) {
      event.preventDefault();
      event.stopPropagation();
      closeCompactAndReturnFocus();
      return;
    }
    if (agentPage) return;

    const target = event.target instanceof HTMLElement ? event.target : null;
    const isTextInput = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement;
    const isButton = Boolean(target?.closest('button'));
    const ensureSurfaceFocus = () => {
      if (!isTextInput && target !== pickerSurfaceRef.current) {
        pickerSurfaceRef.current?.focus({ preventScroll: true });
      }
    };

    if (!event.ctrlKey && !event.metaKey && !event.altKey) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        ensureSurfaceFocus();
        if (filteredModels.length === 0) return;
        const currentIndex = resolvedHighlightedModel ? filteredModels.indexOf(resolvedHighlightedModel) : -1;
        const delta = event.key === 'ArrowDown' ? 1 : -1;
        const nextIndex = currentIndex < 0
          ? (delta > 0 ? 0 : filteredModels.length - 1)
          : (currentIndex + delta + filteredModels.length) % filteredModels.length;
        const nextModel = filteredModels[nextIndex];
        setKeyboardNavActive(true);
        setDraftModel(nextModel);
        if (
          rawPreviewEffort !== null
          && catalogAnswered
          && !isEffortSupported(backend, nextModel, rawPreviewEffort, backendReasoning)
        ) {
          setDraftEffort(null);
        }
        return;
      }

      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        // Always control reasoning effort smoothly without trapping Left/Right
        // inside a text filter cursor.
        event.preventDefault();
        ensureSurfaceFocus();
        if (loadingModels || effortOptions.length === 0) return;
        const choices: Array<string | null> = [null, ...effortOptions];
        const delta = event.key === 'ArrowRight' ? 1 : -1;
        const currentIndex = choices.indexOf(previewEffort);
        const nextIndex = currentIndex < 0
          ? (delta > 0 ? 0 : choices.length - 1)
          : (currentIndex + delta + choices.length) % choices.length;
        setKeyboardNavActive(true);
        if (resolvedHighlightedModel) setDraftModel(resolvedHighlightedModel);
        setDraftEffort(choices[nextIndex]);
        return;
      }

      if (event.key === 'Enter' && !event.shiftKey) {
        // Preserve native Enter activation for any Tab-focused button, and only
        // commit staged selection when keyboard navigation is visibly active.
        if (isButton || !keyboardNavActive) return;
        event.preventDefault();
        event.stopPropagation();
        commitKeyboardSelection();
        return;
      }

      if (!isTextInput && event.key === 'Backspace') {
        if (modelQuery.length === 0) return;
        event.preventDefault();
        ensureSurfaceFocus();
        setKeyboardNavActive(true);
        setModelQuery((prev) => prev.slice(0, -1));
        return;
      }

      if (!isTextInput && !(isButton && event.key === ' ') && isDirectFilterChar(event, modelQuery.length > 0)) {
        event.preventDefault();
        ensureSurfaceFocus();
        setKeyboardNavActive(true);
        setModelQuery((prev) => prev + event.key);
      }
    }
  };

  // The model list body — search, loading/empty states, rows — is shared; only
  // how a row presents its name differs.
  const modelListBody = (renderRow: (model: string, staleSelected: boolean) => React.ReactNode) => (
    <>
      {showModelSearch ? (
        <div className="sticky top-0 z-10 -mx-1.5 mb-1 bg-panel px-1.5 pb-1 pt-0.5">
          <div className="flex items-center gap-1.5 rounded-md border border-edge bg-surface-2 px-2 focus-within:border-cyan/50 shadow-elevation-0">
            <Search className="size-3 shrink-0 text-muted" />
            <Input
              variant="bare"
              value={modelQuery}
              onChange={(e) => setModelQuery(e.target.value)}
              placeholder={t('chat.picker.searchModels')}
              aria-label={t('chat.picker.searchModels')}
              className="h-7 flex-1 text-[11px]"
            />
            {modelQuery.length > 0 && (
              <button
                type="button"
                tabIndex={-1}
                aria-label={t('chat.picker.clearFilter')}
                onClick={() => {
                  setModelQuery('');
                  if (compact) pickerSurfaceRef.current?.focus({ preventScroll: true });
                }}
                className="inline-flex size-4 shrink-0 items-center justify-center rounded text-muted hover:bg-wash hover:text-foreground"
              >
                <X className="size-3" />
              </button>
            )}
          </div>
        </div>
      ) : compact && modelQuery.length > 0 ? (
        <div className="sticky top-0 z-10 -mx-1.5 mb-1 bg-panel px-1.5 pb-1 pt-0.5">
          <div
            data-model-filter=""
            className="flex h-7 items-center gap-1.5 rounded-md border border-cyan/50 bg-surface-2 px-2 shadow-elevation-0"
          >
            <Search className="size-3 shrink-0 text-cyan-ink" />
            <span className="min-w-0 flex-1 truncate text-[11px] text-foreground">{modelQuery}</span>
            <button
              type="button"
              tabIndex={-1}
              aria-label={t('chat.picker.clearFilter')}
              onClick={() => {
                setModelQuery('');
                pickerSurfaceRef.current?.focus({ preventScroll: true });
              }}
              className="inline-flex size-4 shrink-0 items-center justify-center rounded text-muted hover:bg-wash hover:text-foreground"
            >
              <X className="size-3" />
            </button>
          </div>
        </div>
      ) : null}
      {(!backendOffersModels || (!loadingModels && assistantOwnedModel)) ? (
        <div className="flex flex-col gap-1 px-2 py-3 text-[11px] text-muted">
          <span>{t('settings.backends.addAssistant.capModelFallback')}</span>
          {!backendCanResume && (
            <span className="text-[10px] text-muted/80">
              {t('settings.backends.addAssistant.capResumeFallback')}
            </span>
          )}
        </div>
      ) : loadingModels && models.length === 0 ? (
        <div className="flex items-center gap-1.5 px-2 py-3 text-[11px] text-muted">
          <Loader2 className="size-3 animate-spin" />
          {t('common.loading')}
        </div>
      ) : models.length === 0 && !showStaleSelectedModel ? (
        <div className="px-2 py-3 text-[11px] text-muted">{t('chat.picker.noModels')}</div>
      ) : filteredModels.length === 0 && !showStaleSelectedModel ? (
        <div className="px-2 py-3 text-[11px] text-muted">{t('chat.picker.noModelMatch')}</div>
      ) : (
        <>
          {showStaleSelectedModel && staleSelectedModel && renderRow(staleSelectedModel, true)}
          {filteredModels.map((model) => renderRow(model, false))}
        </>
      )}
      {showNewModelsHint && (
        <NewModelsOpened
          models={visibleHintCandidates}
          open={hintExpanded}
          addingId={addingHintId}
          onToggle={() => setHintExpanded((prev) => !prev)}
          onAdd={addHintedModel}
          onDismiss={dismissNewModelsHint}
          renderModelName={(label) => <ModelName label={label} />}
        />
      )}
      {/* Pinned like the search above it: a long model list must not scroll
          the way to add one out of sight. */}
      {openAddModelExit && (
        <div className="sticky -bottom-1.5 z-10 -mx-1.5 -mb-1.5 border-t border-border bg-panel px-1.5 pb-1.5">
          {showNewModelsHint && (
            <NewModelsLine
              models={visibleHintCandidates}
              open={hintExpanded}
              addingId={addingHintId}
              onToggle={() => setHintExpanded((prev) => !prev)}
              onAdd={addHintedModel}
              onDismiss={dismissNewModelsHint}
            />
          )}
          <PickerExitButton label={t('chat.picker.addModel')} onClick={openAddModelExit} />
        </div>
      )}
    </>
  );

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

  const triggerButton = (
        <Button
          type="button"
          variant="outline"
          disabled={disabled}
          title={triggerTitle}
          className={clsx(
            compact
              ? 'inline-flex h-9 min-w-0 items-center justify-start gap-1.5 rounded-lg border-transparent bg-transparent px-2 text-[12px] font-normal shadow-none hover:bg-wash'
              : 'inline-flex h-auto items-center justify-start gap-1.5 rounded-lg border-cyan/40 bg-surface-2 px-2.5 py-1.5 text-[12px] font-normal hover:bg-cyan/[0.06]',
            triggerClassName ?? (compact ? undefined : 'max-w-[62%]'),
          )}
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
              {displayedTriggerEffort && (
                <span
                  data-route-detail="effort"
                  className="h-5 shrink-0 whitespace-nowrap text-[10px] capitalize leading-5 text-muted before:mr-1.5 before:content-['·']"
                >
                  {t(`chat.picker.effortOptions.${displayedTriggerEffort}`, { defaultValue: displayedTriggerEffort })}
                </span>
              )}
            </span>
          ) : (
            <>
              <span className="truncate font-semibold text-foreground">{triggerLabel}</span>
              {currentModel && (
                <>
                  <span className="text-muted">·</span>
                  <span
                    className="truncate font-mono text-[10px] text-muted"
                    title={currentModelLabel !== currentModel ? currentModel : undefined}
                  >
                    {currentModelLabel}
                  </span>
                </>
              )}
              {displayedCurrentEffort && (
                <>
                  <span className="text-muted">·</span>
                  {/* Localize via the same key the column uses so the closed trigger
                      doesn't show raw low/max in zh builds; unknown falls back to raw. */}
                  <span className="shrink-0 text-[10px] capitalize text-muted">
                    {t(`chat.picker.effortOptions.${displayedCurrentEffort}`, { defaultValue: displayedCurrentEffort })}
                  </span>
                </>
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

  if (compact) {
    const agentRowLabel = (routeIsDefault && defaultLabel) || agentLabel;
    const agentList = (
      <div className="flex flex-col">
        <div className="border-b border-border p-1.5">
          <button
            type="button"
            onClick={() => setAgentPage(false)}
            className="flex w-full items-center gap-1 rounded px-1.5 py-1.5 text-left text-[12px] font-semibold text-foreground hover:bg-wash"
          >
            <ChevronLeft className="size-3.5 text-muted" />
            {t('chat.picker.agent')}
          </button>
        </div>
        {/* The popover has no height of its own, so the list bounds and scrolls
            itself on desktop with the way back pinned above it; the phone sheet
            already scrolls its whole body. */}
        <div className="flex flex-col gap-0.5 p-1.5 md:max-h-[min(60vh,420px)] md:overflow-y-auto">
          {defaultLabel && (
            <RouteItem
              active={routeIsDefault}
              onClick={() => {
                pickDefault();
                setAgentPage(false);
              }}
            >
              <Sparkles className="size-3.5 shrink-0 text-cyan-ink" />
              <span className="flex-1 truncate font-semibold">{defaultLabel}</span>
              {routeIsDefault && <Check className="size-3.5 shrink-0" />}
            </RouteItem>
          )}
          {visibleAgents.length === 0 && (
            <div className="px-2 py-3 text-center text-[11px] text-muted">{t('chat.noAgents')}</div>
          )}
          {Object.entries(grouped).map(([be, list]) => {
            const customHeading = list.find((a) => a.backend_display_name && !isConfiguredAssistantId(a.backend_display_name))?.backend_display_name || null;
            const headingLabel = customHeading ?? (isConfiguredAssistantId(be) ? t('common.removedAssistant') : be);
            return (
              <div key={be} className="flex flex-col gap-0.5 pb-1">
                {customHeading || isConfiguredAssistantId(be) ? (
                  <div className="truncate px-2 pt-1.5 text-[10px] font-semibold tracking-[0.01em] text-muted" title={headingLabel}>
                    {headingLabel}
                  </div>
                ) : (
                  <div className="px-2 pt-1.5 font-mono text-[9px] font-bold uppercase tracking-[0.12em] text-muted">
                    {headingLabel}
                  </div>
                )}
                {list.map((agent) => {
                  const active = !routeIsDefault && agent.name === currentAgent;
                  return (
                    <RouteItem
                      key={agent.id}
                      active={active}
                      onClick={() => {
                        pickAgent(agent);
                        setAgentPage(false);
                      }}
                    >
                      <BackendAvatar backend={agent.backend} className="size-3.5 shrink-0" />
                      <span className="flex-1 truncate font-semibold">
                        {agentDisplayLabel(agent, t('common.removedAssistant'))}
                      </span>
                      {agent.model && <span className="truncate font-mono text-[9px] text-muted">{agent.model}</span>}
                      {active && <Check className="size-3.5 shrink-0" />}
                    </RouteItem>
                  );
                })}
              </div>
            );
          })}
          <PickerExitButton label={t('chat.picker.newAgent')} onClick={openNewAgent} />
        </div>
      </div>
    );
    const agentRowContent = (
      <>
        <span className="text-[10px] font-bold uppercase tracking-[0.1em] text-muted">{t('chat.picker.agent')}</span>
        <span className="ml-auto flex min-w-0 items-center gap-1.5">
          {backend && <BackendAvatar backend={backend} className="size-3.5 shrink-0" />}
          <span className="truncate text-[12px] font-semibold text-foreground">{agentRowLabel}</span>
          <ChevronRight className="size-3.5 shrink-0 text-muted" />
        </span>
      </>
    );
    const pickCompactModel = (model: string) => {
      setDraftModel(undefined);
      setDraftEffort(undefined);
      setKeyboardNavActive(false);
      pickModel(model);
    };
    const pickCompactEffort = (effort: string | null) => {
      const modelStaged = draftModel !== undefined || trimmedQuery.length > 0;
      const stagedDifferentModel = Boolean(
        keyboardNavActive && modelStaged && resolvedHighlightedModel && resolvedHighlightedModel !== displayedCurrentModel,
      );
      setDraftModel(undefined);
      setDraftEffort(undefined);
      setKeyboardNavActive(false);
      if (!stagedDifferentModel && currentModelAliased) {
        if (effort === displayedCurrentEffort) return;
        applyPatch({ model: displayedCurrentModel, reasoning_effort: effort });
        return;
      }
      const patch: AgentRoutePatch = { reasoning_effort: effort };
      if (stagedDifferentModel && resolvedHighlightedModel) {
        patch.model = resolvedHighlightedModel;
      }
      applyPatch(patch);
    };
    const displayedEffort = keyboardNavActive ? previewEffort : (displayedCurrentEffort ?? null);
    const srModelLabel = resolvedHighlightedModel ? modelOptionLabel(resolvedHighlightedModel, modelLabels) : null;
    const srEffortLabel = effortOptions.length > 0
      ? (previewEffort ? effortLabel(previewEffort) : defaultEffortLabel)
      : null;
    const srSelection = srModelLabel
      ? (srEffortLabel ? t('chat.picker.srSelection', { model: srModelLabel, effort: srEffortLabel }) : srModelLabel)
      : '';
    const srFilter = modelQuery.length > 0
      ? t('chat.picker.srFilterCount', { query: modelQuery, count: filteredModels.length })
      : '';
    const srAnnouncement = !keyboardNavActive
      ? ''
      : srFilter && srSelection
        ? t('chat.picker.srFilterWithSelection', { filter: srFilter, selection: srSelection })
        : srFilter || srSelection;
    const routeMenu = (
      <div
        ref={pickerSurfaceRef}
        tabIndex={-1}
        role="region"
        aria-label={t('chat.picker.model')}
        data-model-picker-surface=""
        onKeyDown={handleCompactKeyDown}
        className="flex flex-col outline-none"
      >
        <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
          {srAnnouncement}
        </div>
        {!agentLocked && (
          <button
            type="button"
            onClick={() => setAgentPage(true)}
            className="flex items-center gap-2 px-3 py-2.5 text-left transition-colors hover:bg-wash"
          >
            {agentRowContent}
          </button>
        )}
        <RouteColumn title={t('chat.picker.model')} className={clsx('max-h-[40vh]', !agentLocked && 'border-t border-border')}>
          {modelListBody((model, staleSelected) => {
            const label = modelOptionLabel(model, modelLabels);
            const active = staleSelected || model === displayedCurrentModel;
            const highlighted = !staleSelected && keyboardNavActive && model === resolvedHighlightedModel;
            return (
              <RouteItem
                key={staleSelected ? `stale:${model}` : model}
                active={active}
                highlighted={highlighted}
                disabled={!staleSelected && loadingModels}
                aria-current={highlighted ? 'true' : undefined}
                data-model={model}
                data-highlighted={highlighted ? 'true' : undefined}
                buttonRef={staleSelected ? undefined : (node) => {
                  if (node) modelItemRefs.current.set(model, node);
                  else modelItemRefs.current.delete(model);
                }}
                onClick={() => (staleSelected ? setOpen(false) : pickCompactModel(model))}
              >
                <span className="flex min-w-0 flex-1 flex-col">
                  <span className="whitespace-normal break-words font-semibold leading-snug">
                    <ModelName label={label} />
                  </span>
                  {label !== model && (
                    <span className="whitespace-normal break-words font-mono text-[10px] leading-snug text-muted">{model}</span>
                  )}
                </span>
                {active && <Check className="size-3.5 shrink-0" />}
              </RouteItem>
            );
          })}
        </RouteColumn>
        {(showEffortColumn || fastControls) && (
          <div className="border-t border-border p-3">
            <div className={clsx('flex items-center', showEffortColumn && 'pb-2')}>
              <span className="text-[10px] font-bold uppercase tracking-[0.1em] text-muted">
                {showEffortColumn ? t('chat.picker.effort') : t('chat.picker.speed')}
              </span>
              {fastControls && (
                <FastToggle
                  on={fastOn}
                  offered={fastOffered}
                  unconfirmed={fastState === 'unconfirmed'}
                  active={fastActive || fastUnconfirmed}
                  disabled={loadingModels}
                  onToggle={() => onSpeedChange?.(fastOn ? null : 'fast')}
                />
              )}
            </div>
            {showEffortColumn && (
            <>
            {/* One tap per effort, wrapping when a model states many. Hints that
                a column would print under each row are listed below instead. */}
            <div
              role="radiogroup"
              aria-label={t('chat.picker.effort')}
              className="flex flex-wrap gap-0.5 rounded-md border border-edge bg-field p-0.5"
            >
              {refusedEffort && (
                <EffortChip
                  active={displayedEffort === refusedEffort}
                  refused
                  label={effortLabel(refusedEffort)}
                  onClick={() => setOpen(false)}
                />
              )}
              <EffortChip
                active={!displayedEffort}
                disabled={loadingModels}
                label={defaultEffortLabel}
                onClick={() => pickCompactEffort(null)}
              />
              {effortOptions.map((opt) => (
                <EffortChip
                  key={opt}
                  active={opt === displayedEffort}
                  disabled={loadingModels}
                  label={effortLabel(opt)}
                  hint={notOnLabel(opt)}
                  onClick={() => pickCompactEffort(opt)}
                />
              ))}
            </div>
            {refusedEffort && (
              <p className="pt-1.5 text-[10px] leading-snug text-gold-ink">{t('chat.picker.effortRefused')}</p>
            )}
            {effortOptions.map((opt) => {
              const notOn = notOnLabel(opt);
              return notOn ? (
                <p key={opt} className="flex gap-1.5 pt-1 text-[10px] leading-snug text-muted">
                  <span className="shrink-0 font-semibold">{effortLabel(opt)}</span>
                  <span>{notOn}</span>
                </p>
              ) : null;
            })}
            </>
            )}
            {/* A touch screen has no hover for the toggle's explanation: it is
                written out while the route asks for the fast tier. */}
            {fastActive && (
              <p className="pt-1.5 text-[10px] leading-snug text-muted [@media(hover:hover)]:hidden">
                {t('chat.picker.fastCaption')}
              </p>
            )}
            {/* Not a hover detail: the Session pays for a tier it may not be
                getting, so every device reads it while Fast is on. */}
            {fastUnconfirmed && (
              <p className="flex items-start gap-1 pt-1.5 text-[10px] leading-snug text-gold-ink">
                <TriangleAlert aria-hidden className="mt-px size-3 shrink-0" />
                <span>{t('chat.picker.fastUnconfirmedNote')}</span>
              </p>
            )}
          </div>
        )}
        {keyboardNavActive && (
          <div className="hidden border-t border-border px-3 py-1.5 text-[10px] text-muted md:block">
            {effortOptions.length > 0 ? t('chat.picker.keyboardHintWithEffort') : t('chat.picker.keyboardHint')}
          </div>
        )}
      </div>
    );
    return (
      <>
        <ResponsiveMenu
          open={open}
          onOpenChange={(next) => {
            setOpen(next);
            if (!next) {
              setAgentPage(false);
              setDraftModel(undefined);
              setDraftEffort(undefined);
              setKeyboardNavActive(false);
            }
          }}
          onOpenAutoFocus={(event) => {
            if (!pickerSurfaceRef.current) return;
            event.preventDefault();
            pickerSurfaceRef.current.focus({ preventScroll: true });
          }}
          onEscapeKeyDown={() => {
            returnFocusToComposerRef.current = true;
            setAgentPage(false);
            setDraftModel(undefined);
            setDraftEffort(undefined);
            setKeyboardNavActive(false);
          }}
          onCloseAutoFocus={(event) => {
            if (!returnFocusToComposerRef.current) return;
            returnFocusToComposerRef.current = false;
            if (onReturnFocus) {
              event.preventDefault();
              onReturnFocus();
            }
          }}
          contentDataAttribute="data-route-picker-content"
          trigger={triggerButton}
          sheetTitle={t('chat.picker.sheetTitle')}
          sheetCloseLabel={t('common.done')}
          className="w-[320px] max-w-[92vw] overflow-hidden p-0"
          align={align}
          modal={modal}
        >
          {agentPage && !agentLocked ? agentList : routeMenu}
        </ResponsiveMenu>
        {addModel.dialog}
      </>
    );
  }

  return (
    <>
      <Popover open={open} onOpenChange={setOpen} modal={modal}>
        <PopoverTrigger asChild>
          {triggerButton}
        </PopoverTrigger>
        <PopoverContent align={align} className="z-50 max-h-[70vh] w-[680px] max-w-[92vw] overflow-y-auto p-0">
          {/* On phones the columns stack into one scrollable list; sm+ keeps the
              side-by-side cascading menu. Model gets the widest track (long ids)
              and Effort the narrowest (short labels). When the picked model states
              no efforts the menu is a two-column cascade: an Effort column with a
              heading and nothing under it would look like a list that failed. */}
          <div
            className={clsx(
              'grid grid-cols-1 divide-y divide-border sm:divide-x sm:divide-y-0',
              showEffortColumn ? 'sm:grid-cols-[1fr_1.35fr_0.7fr]' : 'sm:grid-cols-[1fr_1.35fr]',
            )}
          >
            {/* Column 1 — Agent */}
            <RouteColumn title={t('chat.picker.agent')}>
              {agentLocked ? (
                <div className="flex items-center gap-2 rounded bg-cyan/[0.10] px-2 py-1.5 text-[12px] text-cyan-ink">
                  {backend && <BackendAvatar backend={backend} className="size-3.5 shrink-0" />}
                  <span className="flex-1 truncate font-semibold">{agentLabel}</span>
                </div>
              ) : (
              <>
              {/* Default option: clears the route back to inherited defaults after
                  picking an explicit agent, without a page refresh. */}
              {defaultLabel && (
                <RouteItem
                  active={routeIsDefault}
                  onClick={pickDefault}
                >
                  <Sparkles className="size-3.5 shrink-0 text-cyan-ink" />
                  <span className="flex-1 truncate font-semibold">{defaultLabel}</span>
                </RouteItem>
              )}
              {visibleAgents.length === 0 && (
                <div className="px-2 py-3 text-center text-[11px] text-muted">{t('chat.noAgents')}</div>
              )}
              {Object.entries(grouped).map(([be, list]) => {
                const customHeading = list.find((a) => a.backend_display_name && !isConfiguredAssistantId(a.backend_display_name))?.backend_display_name || null;
                const headingLabel = customHeading ?? (isConfiguredAssistantId(be) ? t('common.removedAssistant') : be);
                return (
                  <div key={be} className="flex flex-col gap-0.5 pb-1">
                    {customHeading || isConfiguredAssistantId(be) ? (
                      <div className="truncate px-2 pt-1.5 text-[10px] font-semibold tracking-[0.01em] text-muted" title={headingLabel}>
                        {headingLabel}
                      </div>
                    ) : (
                      <div className="px-2 pt-1.5 font-mono text-[9px] font-bold uppercase tracking-[0.12em] text-muted">
                        {headingLabel}
                      </div>
                    )}
                    {list.map((agent) => (
                      <RouteItem
                        key={agent.id}
                        active={!routeIsDefault && agent.name === currentAgent}
                        onClick={() => pickAgent(agent)}
                      >
                        <span className="flex-1 truncate font-semibold">
                          {agentDisplayLabel(agent, t('common.removedAssistant'))}
                        </span>
                        {agent.model && <span className="truncate font-mono text-[9px] text-muted">{agent.model}</span>}
                      </RouteItem>
                    ))}
                  </div>
                );
              })}
              <PickerExitButton label={t('chat.picker.newAgent')} onClick={openNewAgent} />
            </>
            )}
          </RouteColumn>

          {/* Column 2 — Model (lazy-loaded for the active backend). Its own
              scroll box on phones too, where the columns stack: the sticky search
              and Add model rows pin to the nearest scroll box, and a column that
              never scrolls would leave them at the far ends of a long list. */}
          <RouteColumn title={t('chat.picker.model')} className="max-h-[45vh]">
            {modelListBody((model, staleSelected) => (
              <RouteItem
                key={staleSelected ? `stale:${model}` : model}
                active={staleSelected || model === displayedCurrentModel}
                disabled={!staleSelected && loadingModels}
                onClick={() => (staleSelected ? setOpen(false) : pickModel(model))}
              >
                {/* Full id always visible (wraps instead of truncating); the
                    provider/vendor prefix on OpenCode ids is de-emphasized so the
                    model name itself stands out. */}
                <span className="min-w-0 flex-1 whitespace-normal break-words text-left font-mono text-[11px] leading-snug">
                  <ModelName label={modelOptionLabel(model, modelLabels)} />
                </span>
              </RouteItem>
            ))}
          </RouteColumn>

          {/* Column 3 — Effort (uses per-model catalog entries when available) */}
          {showEffortColumn && (
            <RouteColumn title={t('chat.picker.effort')}>
              {refusedEffort && (
                <RouteItem active onClick={() => setOpen(false)}>
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span className="capitalize">{effortLabel(refusedEffort)}</span>
                    <span className="text-[10px] leading-snug text-gold-ink">{t('chat.picker.effortRefused')}</span>
                  </span>
                </RouteItem>
              )}
              {/* No effort set is a state too: the model's own default runs, and
                  the menu says so rather than showing no choice at all. */}
              <RouteItem
                active={!displayedCurrentEffort}
                disabled={loadingModels}
                onClick={() => pickEffort(null)}
              >
                <span className="flex min-w-0 flex-1 flex-col">
                  <span>{defaultEffortLabel}</span>
                  <span className="text-[10px] leading-snug text-muted">{defaultEffortHint}</span>
                </span>
              </RouteItem>
              {effortOptions.map((opt) => {
                const notOn = notOnLabel(opt);
                return (
                  <RouteItem
                    key={opt}
                    active={opt === displayedCurrentEffort}
                    disabled={loadingModels}
                    onClick={() => pickEffort(opt)}
                  >
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="capitalize">{effortLabel(opt)}</span>
                      {notOn && <span className="text-[10px] leading-snug text-muted">{notOn}</span>}
                    </span>
                  </RouteItem>
                );
              })}
            </RouteColumn>
          )}
        </div>
      </PopoverContent>
    </Popover>
    {addModel.dialog}
    </>
  );
};

// One effort in the compact menu's radio group. A refused saved effort stays
// checked and gold: routing still sends it, so it shows as itself. Each segment
// is as wide as its label and shares what the row leaves over, so a long label
// stays inside its segment at the 320px menu; a row that cannot hold them all
// wraps rather than overflowing.
// ui/design: chat/composer/route-picker-long-efforts
export const EffortChip: React.FC<{
  active: boolean;
  label: string;
  onClick: () => void;
  disabled?: boolean;
  hint?: string | null;
  refused?: boolean;
}> = ({ active, label, onClick, disabled, hint, refused }) => (
  <button
    type="button"
    role="radio"
    aria-checked={active}
    disabled={disabled}
    title={hint ?? undefined}
    onClick={onClick}
    className={clsx(
      'flex-auto whitespace-nowrap rounded-[4px] border px-1.5 py-1.5 text-[12px] capitalize transition-colors',
      'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60',
      refused
        ? 'border-gold/40 bg-gold/10 font-bold text-gold-ink'
        : active
          ? 'border-cyan/40 bg-cyan-soft font-bold text-cyan-ink'
          : 'border-transparent font-medium text-muted hover:text-foreground',
      hint && !active && 'underline decoration-dotted underline-offset-4',
    )}
  >
    {label}
  </button>
);

export const RouteColumn: React.FC<{ title: string; className?: string; children: React.ReactNode }> = ({ title, className, children }) => (
  <div className={clsx('flex min-w-0 flex-col overflow-y-auto p-1.5 sm:max-h-[320px]', className)}>
    <div className="px-2 pb-1 pt-0.5 text-[10px] font-bold uppercase tracking-[0.1em] text-muted">{title}</div>
    {children}
  </div>
);

// The "+ …" row closing a column: it leaves the picker for the page where that
// column's list is edited.
export const PickerExitButton: React.FC<{ label: string; onClick: () => void }> = ({ label, onClick }) => (
  <Button
    type="button"
    variant="ghost"
    size="sm"
    onClick={onClick}
    className="mt-1 h-auto w-full justify-start gap-1.5 rounded px-2 py-1.5 text-[11px] font-medium text-cyan-ink hover:bg-cyan/[0.08] hover:text-cyan-ink"
  >
    <Plus className="size-3.5" />
    {label}
  </Button>
);

// A picker row on the shared Button primitive (variant + className overrides)
// so it inherits the design system's focus/disabled behavior.
export const RouteItem: React.FC<{
  id?: string;
  active: boolean;
  highlighted?: boolean;
  disabled?: boolean;
  buttonRef?: React.Ref<HTMLButtonElement>;
  'aria-current'?: 'true';
  'data-model'?: string;
  'data-highlighted'?: string;
  onClick: () => void;
  children: React.ReactNode;
}> = ({ id, active, highlighted = false, disabled, buttonRef, 'aria-current': ariaCurrent, 'data-model': dataModel, 'data-highlighted': dataHighlighted, onClick, children }) => (
  <Button
    ref={buttonRef}
    id={id}
    type="button"
    variant="ghost"
    size="sm"
    disabled={disabled}
    aria-current={ariaCurrent}
    data-model={dataModel}
    data-highlighted={dataHighlighted}
    onClick={onClick}
    className={clsx(
      'h-auto w-full justify-start gap-2 rounded px-2 py-1.5 text-left text-[12px] font-normal',
      highlighted
        ? 'bg-cyan/[0.14] text-cyan-ink ring-1 ring-inset ring-cyan/45 hover:bg-cyan/[0.14] hover:text-cyan-ink'
        : active
          ? 'bg-cyan/[0.10] text-cyan-ink hover:bg-cyan/[0.10] hover:text-cyan-ink'
          : 'text-foreground hover:bg-wash',
    )}
  >
    {children}
  </Button>
);

// Renders a model id with its OpenCode-style `provider/vendor/` prefix muted so
// the model name (the last path segment, what actually differs) reads first.
// No `/` (claude / codex) → the whole id shows plainly.
export const ModelName: React.FC<{ label: string }> = ({ label }) => {
  const cut = label.lastIndexOf('/');
  if (cut < 0) return <>{label}</>;
  return (
    <>
        <span className="text-muted">{label.slice(0, cut + 1)}</span>
        {label.slice(cut + 1)}
    </>
  );
};

// The fast-mode bolt: a slim filled glyph, quiet enough to sit beside the
// chevron without competing with the route's name. Hollow while the last fast
// response did not confirm the tier: asked for, not filled. Colour comes from
// the caller.
const FAST_BOLT_PATH = 'M13.6 2.2 6.4 13.1h5l-1.5 8.7 7.7-11.4h-5.2z';

const FastMark: React.FC<React.SVGProps<SVGSVGElement> & { hollow?: boolean }> = ({ className, hollow, ...props }) => (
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

// The Fast toggle beside the effort heading. Hover or keyboard focus explains
// it; a click's focus does not, so the tip never lingers over the model list.
// It stays switchable where the last fast response did not confirm the tier: a
// user may try it, or stop paying for it. Only a model whose hop offers no fast
// tier keeps the choice without changing it here.
export const FastToggle: React.FC<{
  on: boolean;
  offered: boolean;
  unconfirmed: boolean;
  active: boolean;
  disabled?: boolean;
  onToggle: () => void;
}> = ({ on, offered, unconfirmed, active, disabled, onToggle }) => {
  const { t } = useTranslation();
  const tipId = useId();
  return (
    <span className="group/fast relative ml-auto">
      <button
        type="button"
        aria-pressed={on}
        aria-describedby={tipId}
        disabled={disabled || !(offered || unconfirmed)}
        onClick={onToggle}
        className={clsx(
          'inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold transition-colors',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
          active ? 'border-gold/30 bg-gold-soft text-gold-ink/80' : 'border-edge text-muted hover:text-foreground bg-field',
        )}
      >
        <FastMark hollow={on && unconfirmed} className={active ? (unconfirmed ? 'text-gold/70' : 'text-gold/60') : undefined} />
        {t('chat.picker.fast')}
      </button>
      <span
        id={tipId}
        role="tooltip"
        className="pointer-events-none absolute bottom-full right-0 z-50 mb-1.5 w-56 rounded-md bg-foreground px-2.5 py-2 text-[11px] leading-snug text-background opacity-0 shadow-elevation-2 transition-opacity group-hover/fast:opacity-100 group-has-[:focus-visible]/fast:opacity-100"
      >
        <span className="block font-semibold">{t('chat.picker.fastTitle')}</span>
        <span className="block">{t('chat.picker.fastDescription')}</span>
        <span className="block text-background/65">
          {offered
            ? t('chat.picker.fastScope')
            : unconfirmed
              ? t('chat.picker.fastUnconfirmed')
              : t('chat.picker.fastUnavailable')}
        </span>
      </span>
    </span>
  );
};
