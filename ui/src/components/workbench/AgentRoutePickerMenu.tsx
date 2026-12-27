import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { Check, ChevronLeft, ChevronRight, Loader2, Plus, Search, Sparkles, X } from 'lucide-react';
import clsx from 'clsx';

import { useApi } from '../../context/ApiContext';
import type { VibeAgentBrief } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { ToastContext } from '../../context/ToastContext';
import { isSelectableAgent, liveBotAgentNames } from '../../lib/bots';
import {
  actionShortcutMatches,
  isPlainEscape,
} from '../../lib/actionShortcuts';
import { isComposingKey } from '../../lib/imeComposition';
import type { EffortMenu, ModelCandidate } from '../settings/models/types';
import {
  hubCatalogModels,
  loadBackendModelsWithRefresh,
  modelOptionLabel,
  supersedesHubAnswer,
  type BackendModels,
} from '../../lib/backendModels';
import { useAddModelDialog } from '../../lib/useAddModelDialog';
import { displayEffortForMenu, isEffortSupported, matchedMenuEffort, refusedSavedEffort, resolveEffortOptions } from '../../lib/effortOptions';
import { useSourceNames } from '../../lib/useSourceNames';
import {
  invalidateEffortMenus,
  rememberEffortMenus,
  rememberFastModels,
  rememberModelLabels,
} from '../../lib/modelLabelMemory';
import { useRouteSurfaceActive, useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { ResponsiveMenu } from '../ui/responsive-menu';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { BackendAvatar } from '../visual/BackendIcon';
import { agentDisplayLabel, getBackendUiMeta, isConfiguredAssistantId } from '@/lib/agentBackends';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { isConversationShortcutBlocked } from './chatShortcuts';
import { NewModelsLine, NewModelsOpened } from './VibeyNewModelsHint';
import { AgentRouteTrigger } from './AgentRouteTrigger';
import { FastToggle, FastUnconfirmedNote } from './FastToggle';
export { FastToggle };
import {
  useAgentRouteTriggerData,
  type AgentRoutePatch,
  type AgentRoutePickerProps,
  type AgentRouteValue,
} from './useAgentRouteTriggerData';

export type { AgentRoutePatch, AgentRoutePickerProps, AgentRouteValue };

type AgentRoutePickerMenuProps = AgentRoutePickerProps & {
  initialOpen?: boolean;
  initialKeyboardNavActive?: boolean;
};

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
export const AgentRoutePickerMenu: React.FC<AgentRoutePickerMenuProps> = ({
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
  initialOpen = false,
  initialKeyboardNavActive = false,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const authorization = useInstanceAuthorization();
  const toast = useContext(ToastContext);
  const navigate = useNavigate();
  const [open, setOpen] = useState(initialOpen);
  // The compact menu's Agent list is a second page, not a column.
  const [agentPage, setAgentPage] = useState(false);
  // Compact keyboard navigation stages model + effort until Enter commits or
  // Escape discards without writing.
  const [draftModel, setDraftModel] = useState<string | undefined>(undefined);
  const [draftEffort, setDraftEffort] = useState<string | null | undefined>(undefined);
  const [keyboardNavActive, setKeyboardNavActive] = useState(initialKeyboardNavActive);
  const pickerSurfaceRef = useRef<HTMLDivElement | null>(null);
  const modelItemRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const returnFocusToComposerRef = useRef(false);
  const [modelsByBackend, setModelsByBackend] = useState<Record<string, string[]>>({});
  const [modelLabelsByBackend, setModelLabelsByBackend] = useState<Record<string, Record<string, string>>>({});
  const [modelDisplayIdsByBackend, setModelDisplayIdsByBackend] = useState<Record<string, Record<string, string>>>({});
  const [modelFamilyIdsByBackend, setModelFamilyIdsByBackend] = useState<Record<string, Record<string, string>>>({});
  const [reasoningByBackend, setReasoningByBackend] = useState<
    Record<string, Record<string, ReasoningOption[]>>
  >({});
  // Per backend, per model: what routing would do with its efforts now (Model
  // Hub's `effort_menu`), for the column's "not on: <Source>" hints and a saved
  // effort it refuses everywhere.
  const [effortMenusByBackend, setEffortMenusByBackend] = useState<
    Record<string, Record<string, EffortMenu>>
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
  const [settledBackends, setSettledBackends] = useState<Record<string, boolean>>({});
  const [modelsErrorByBackend, setModelsErrorByBackend] = useState<Record<string, boolean>>({});
  const [modelRetryNonce, setModelRetryNonce] = useState(0);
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

  const {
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
    displayedEffort: rememberedDisplayedEffort,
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
  } = useAgentRouteTriggerData({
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
    open,
  });
  const backendOffersModels = displayedAgent?.backend_capabilities?.offers_models !== false;
  const backendCanResume = displayedAgent?.backend_capabilities?.can_resume !== false;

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
      setSettledBackends((prev) => {
        if (!prev.opencode) return prev;
        const next = { ...prev };
        delete next.opencode;
        return next;
      });
      setModelsErrorByBackend((prev) => {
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
  const [prevSurfaceActive, setPrevSurfaceActive] = useState(surfaceActive);
  if (prevSurfaceActive !== surfaceActive) {
    setPrevSurfaceActive(surfaceActive);
    if (!surfaceActive) {
      setModelsByBackend({});
      setModelLabelsByBackend({});
      setReasoningByBackend({});
      setEffortMenusByBackend({});
      setCatalogSourceByBackend({});
      setSettledBackends({});
      setModelsErrorByBackend({});
    }
  }
  const prevMenuSurfaceActiveRef = useRef(surfaceActive);
  useEffect(() => {
    const wasActive = prevMenuSurfaceActiveRef.current;
    prevMenuSurfaceActiveRef.current = surfaceActive;
    if (surfaceActive) return;
    loadedModelBackendsRef.current.clear();
    hubBackendsRef.current.clear();
    directTrialBackendsRef.current.clear();
    if (wasActive) invalidateEffortMenus();
  }, [surfaceActive]);

  const grouped = useMemo(() => {
    const groups: Record<string, VibeAgentBrief[]> = {};
    for (const agent of visibleAgents) {
      (groups[agent.backend] ||= []).push(agent);
    }
    return groups;
  }, [visibleAgents]);

  const clearBackendCatalog = useCallback((targetBackend: string) => {
    loadedModelBackendsRef.current.delete(targetBackend);
    hubBackendsRef.current.delete(targetBackend);
    directTrialBackendsRef.current.delete(targetBackend);
    const omit = <T,>(prev: Record<string, T>): Record<string, T> => {
      if (!Object.prototype.hasOwnProperty.call(prev, targetBackend)) return prev;
      const next = { ...prev };
      delete next[targetBackend];
      return next;
    };
    setModelsByBackend(omit);
    setModelLabelsByBackend(omit);
    setModelDisplayIdsByBackend(omit);
    setModelFamilyIdsByBackend(omit);
    setReasoningByBackend(omit);
    setEffortMenusByBackend(omit);
    setCatalogSourceByBackend(omit);
  }, []);

  const retryModelLoad = useCallback(() => {
    if (!backend) return;
    loadedModelBackendsRef.current.delete(backend);
    setSettledBackends((prev) => {
      if (!prev[backend]) return prev;
      const next = { ...prev };
      delete next[backend];
      return next;
    });
    setModelsErrorByBackend((prev) => {
      if (!prev[backend]) return prev;
      const next = { ...prev };
      delete next[backend];
      return next;
    });
    setModelRetryNonce((n) => n + 1);
  }, [backend]);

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
    const cancel = loadBackendModelsWithRefresh(
      api,
      backend,
      (result) => {
        const { models, modelLabels, modelDisplayIds, modelFamilyIds, reasoningOptions, effortMenus, catalogRefreshPending, catalogSource } = result;
        const knownHub = hubBackendsRef.current.has(backend);
        const knownDirectTrial = directTrialBackendsRef.current.has(backend);
        const hubOnlyUnread = result.hubUnread === true && !getBackendUiMeta(backend).capabilities.supports_cli;
        if (hubOnlyUnread) {
          loadedBackends.delete(backend);
          setReasoningByBackend((prev) => ({ ...prev, [backend]: prev[backend] ?? {} }));
          setModelsErrorByBackend((prev) => ({ ...prev, [backend]: true }));
          setSettledBackends((prev) => (prev[backend] ? prev : { ...prev, [backend]: true }));
          return;
        }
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
          || backend === 'antigravity' // Each ACP session can narrow the public menu.
          || hubBackendsRef.current.has(backend)
          || directTrialBackendsRef.current.has(backend);
        setSettledBackends((prev) => (prev[backend] ? prev : { ...prev, [backend]: true }));
        // A transient failure returns the native fallback: the last Hub or trial answer stands.
        if (!supersedesHubAnswer(result, knownHub || knownDirectTrial)) {
          setModelsErrorByBackend((prev) => ({ ...prev, [backend]: true }));
          return;
        }
        setModelsErrorByBackend((prev) => {
          if (!prev[backend]) return prev;
          const next = { ...prev };
          delete next[backend];
          return next;
        });
        setReasoningByBackend((prev) => ({ ...prev, [backend]: reasoningOptions ?? {} }));
        setEffortMenusByBackend((prev) => ({ ...prev, [backend]: effortMenus ?? {} }));
        setCatalogSourceByBackend((prev) => ({ ...prev, [backend]: catalogSource }));
        setModelsByBackend((prev) => ({ ...prev, [backend]: models }));
        setModelLabelsByBackend((prev) => ({ ...prev, [backend]: modelLabels ?? {} }));
        setModelDisplayIdsByBackend((prev) => ({ ...prev, [backend]: modelDisplayIds ?? {} }));
        setModelFamilyIdsByBackend((prev) => ({ ...prev, [backend]: modelFamilyIds ?? {} }));
        // Closed pickers anywhere name their model from this answer.
        rememberModelLabels(backend, modelLabels ?? {});
        // An unread Hub says nothing about which models run fast or how efforts alias.
        if (!result.hubUnread) {
          rememberEffortMenus(backend, effortMenus ?? {});
          rememberFastModels(backend, { offered: result.fastModels ?? [], unconfirmed: result.fastUnconfirmed ?? [] });
        }
      },
      (err) => {
        loadedBackends.delete(backend);
        if (isAuthorizationRefusal(err)) {
          clearBackendCatalog(backend);
          // No catalog to consult: keep the backend's own effort ladder and current active row.
          setReasoningByBackend((prev) => ({ ...prev, [backend]: {} }));
        } else {
          // No catalog to consult: keep any known ladder or fall back to the backend's own.
          setReasoningByBackend((prev) => ({ ...prev, [backend]: prev[backend] ?? {} }));
        }
        setModelsErrorByBackend((prev) => ({ ...prev, [backend]: true }));
        setSettledBackends((prev) => (prev[backend] ? prev : { ...prev, [backend]: true }));
      },
      { quiet: true },
    );
    return () => {
      cancel();
      if (reloadOnNextOpen) {
        loadedBackends.delete(backend);
        setSettledBackends((prev) => {
          if (!prev[backend]) return prev;
          const next = { ...prev };
          delete next[backend];
          return next;
        });
      }
    };
  }, [open, surfaceActive, backend, backendOffersModels, api, modelRetryNonce, clearBackendCatalog]);

  // Start each open (and every backend switch) from the full, unfiltered list.
  const [prevMenuResetKey, setPrevMenuResetKey] = useState({ backend, open });
  if (prevMenuResetKey.backend !== backend || prevMenuResetKey.open !== open) {
    setPrevMenuResetKey({ backend, open });
    setModelQuery('');
    setDraftModel(undefined);
    setDraftEffort(undefined);
    if (!open) setKeyboardNavActive(false);
  }

  const backendModelsLoaded = Boolean(backend && Object.prototype.hasOwnProperty.call(modelsByBackend, backend));
  const backendModelsFailed = Boolean(backend && modelsErrorByBackend[backend]);
  const loadingModels = Boolean(open && surfaceActive && backend && backendOffersModels && !settledBackends[backend]);
  const models = modelsByBackend[backend] ?? [];
  const modelLabels = modelLabelsByBackend[backend] ?? {};
  const modelDisplayIds = modelDisplayIdsByBackend[backend] ?? {};
  const modelFamilyIds = modelFamilyIdsByBackend[backend] ?? {};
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
  const staleSelectedModel =
    catalogAnswered
    && !assistantOwnedModel
    && Boolean(selectedModel)
    && !models.includes(selectedModel!)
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
          modelOptionLabel(m, modelLabels).toLowerCase().includes(trimmedQuery) ||
          (modelFamilyIds[m]?.toLowerCase().includes(trimmedQuery) ?? false),
      )
    : models;
  const resolvedHighlightedModel = useMemo(() => {
    if (!open || !compact || filteredModels.length === 0) return null;
    if (draftModel !== undefined && filteredModels.includes(draftModel)) return draftModel;
    if (currentModel && filteredModels.includes(currentModel)) return currentModel;
    if (effectiveModel && filteredModels.includes(effectiveModel)) return effectiveModel;
    return filteredModels[0] ?? null;
  }, [compact, currentModel, draftModel, effectiveModel, filteredModels, open]);
  // In compact keyboard navigation, effort options and hints follow the
  // highlighted model (or hide cleanly when a filter matches zero models).
  const previewModel = compact && open && !agentPage && keyboardNavActive
    ? resolvedHighlightedModel
    : currentModel;
  // Resolve efforts against the inherited Agent model when the session has no
  // explicit model override (including locked Bot routes) so declared family
  // efforts and exact-route refusals follow the inherited member without
  // materializing it into the session override on an effort-only change.
  const effortLookupModel = previewModel ?? effectiveModel;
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
  const effortNotOn = (effortLookupModel && effortMenus?.[effortLookupModel]?.not_on) || null;
  // Routing now refuses the saved effort on every hop: it is out of the menu, but
  // the route still sends it, so it shows as itself and says so.
  const refusedEffort = catalogAnswered && previewModel === currentModel && draftEffort === undefined
    ? refusedSavedEffort(currentEffort, effortLookupModel, effortMenus)
    : null;
  const rawPreviewEffort = draftEffort !== undefined ? draftEffort : (currentEffort ?? null);
  const previewEffort = useMemo(() => {
    if (!compact || !open || agentPage || !keyboardNavActive) return currentEffort ?? null;
    if (resolvedHighlightedModel === null) return null;
    if (rawPreviewEffort === null) return null;
    if (refusedEffort !== null && rawPreviewEffort === refusedEffort) return rawPreviewEffort;
    if (!catalogAnswered) return rawPreviewEffort;
    return isEffortSupported(backend, resolvedHighlightedModel, rawPreviewEffort, backendReasoning, effortMenus)
      ? rawPreviewEffort
      : null;
  }, [agentPage, backend, backendReasoning, catalogAnswered, compact, currentEffort, effortMenus, keyboardNavActive, open, rawPreviewEffort, refusedEffort, resolvedHighlightedModel]);
  const displayedPreviewEffort =
    refusedEffort !== null && previewEffort === refusedEffort
      ? refusedEffort
      : (matchedMenuEffort(previewEffort, effortLookupModel, effortOptions, effortMenus) ?? previewEffort);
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
  const pickModel = (model: string, reasoning = backendReasoning, menus = effortMenus) => {
    const patch: AgentRoutePatch = { model };
    // Switching to a model whose effort set (including working aliases) no
    // longer accepts the current effort: clear it in the same patch so the
    // displayed route matches what dispatches. Preserving a supported alias
    // keeps the raw saved value intact across round-trips (e.g. GPT xhigh ->
    // Carbon -> GPT) while Carbon displays the canonical representative.
    if (model !== currentModel && !isEffortSupported(backend, model, currentEffort, reasoning, menus)) {
      patch.reasoning_effort = null;
    }
    applyPatch(patch);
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
      setModelDisplayIdsByBackend((prev) => ({ ...prev, [backend]: catalog.modelDisplayIds ?? {} }));
      setModelFamilyIdsByBackend((prev) => ({ ...prev, [backend]: catalog.modelFamilyIds ?? {} }));
      setReasoningByBackend((prev) => ({ ...prev, [backend]: catalog.reasoningOptions ?? {} }));
      setEffortMenusByBackend((prev) => ({ ...prev, [backend]: catalog.effortMenus ?? {} }));
      if (!catalog.hubUnread) rememberEffortMenus(backend, catalog.effortMenus ?? {});
    }
    if (model) pickModel(model, catalog?.reasoningOptions ?? backendReasoning, catalog?.effortMenus ?? effortMenus);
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
  const effortMenusRef = useRef(effortMenus);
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
    effortMenusRef.current = effortMenus;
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
          setModelDisplayIdsByBackend((prev) => ({ ...prev, vibey: catalog.modelDisplayIds ?? {} }));
          setModelFamilyIdsByBackend((prev) => ({ ...prev, vibey: catalog.modelFamilyIds ?? {} }));
          setReasoningByBackend((prev) => ({ ...prev, vibey: catalog.reasoningOptions ?? {} }));
          setEffortMenusByBackend((prev) => ({ ...prev, vibey: catalog.effortMenus ?? {} }));
          rememberModelLabels('vibey', catalog.modelLabels ?? {});
          if (!catalog.hubUnread) rememberEffortMenus('vibey', catalog.effortMenus ?? {});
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
          pickModelRef.current(
            candidate.id,
            catalog?.reasoningOptions ?? backendReasoningRef.current,
            catalog?.effortMenus ?? effortMenusRef.current,
          );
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
  const displayedInheritedEffort =
    inheritedEffort && catalogAnswered && !refusedSavedEffort(inheritedEffort, effortLookupModel, effortMenus)
      ? (matchedMenuEffort(inheritedEffort, effortLookupModel, effortOptions, effortMenus) ?? inheritedEffort)
      : inheritedEffort;
  const defaultEffortLabel = displayedInheritedEffort
    ? t('chat.picker.effortDefaultNamed', { effort: effortLabel(displayedInheritedEffort) })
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
    const modelChanged = currentModel ? nextModel !== currentModel : nextModel !== effectiveModel;
    const effortChanged = nextEffort !== (currentEffort ?? null);
    if (modelChanged || effortChanged) {
      const patch: AgentRoutePatch = {};
      if (modelChanged) {
        patch.model = nextModel;
        const validEffort =
          nextEffort !== null && isEffortSupported(backend, nextModel, nextEffort, backendReasoning, effortMenus)
            ? nextEffort
            : null;
        if (validEffort !== (currentEffort ?? null)) {
          patch.reasoning_effort = validEffort;
        }
      } else {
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
          && !isEffortSupported(backend, nextModel, rawPreviewEffort, backendReasoning, effortMenus)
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
        const currentIndex = choices.indexOf(displayedPreviewEffort);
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
      {(!backendOffersModels || (!loadingModels && !backendModelsFailed && assistantOwnedModel)) ? (
        <div className="flex flex-col gap-1 px-2 py-3 text-[11px] text-muted">
          <span>{t('settings.backends.addAssistant.capModelFallback')}</span>
          {!backendCanResume && (
            <span className="text-[10px] text-muted/80">
              {t('settings.backends.addAssistant.capResumeFallback')}
            </span>
          )}
        </div>
      ) : loadingModels && !backendModelsLoaded ? (
        <div className="flex items-center gap-1.5 px-2 py-3 text-[11px] text-muted">
          <Loader2 className="size-3 animate-spin" />
          {t('common.loading')}
        </div>
      ) : backendModelsFailed && models.length === 0 ? (
        <>
          <div role="alert" className="flex flex-col gap-1.5 px-2 py-2.5 text-[11px] text-destructive-ink">
            <span>{t('waits.loadErrorInitial')}</span>
            <div>
              <button
                type="button"
                onClick={retryModelLoad}
                className="inline-flex items-center rounded border border-edge bg-surface px-2 py-0.5 text-[11px] font-medium text-foreground hover:bg-wash"
              >
                {t('common.retry')}
              </button>
            </div>
          </div>
          {showStaleSelectedModel && staleSelectedModel && renderRow(staleSelectedModel, true)}
        </>
      ) : models.length === 0 && !showStaleSelectedModel ? (
        <div className="px-2 py-3 text-[11px] text-muted">{t('chat.picker.noModels')}</div>
      ) : (
        <>
          {backendModelsFailed && (
            <div
              role="alert"
              className="mx-1 mb-1 flex items-center justify-between gap-2 rounded border border-destructive/35 bg-destructive/[0.06] px-2 py-1 text-[10.5px] text-destructive-ink"
            >
              <span className="min-w-0 truncate">{t('waits.loadError')}</span>
              <button
                type="button"
                onClick={retryModelLoad}
                className="shrink-0 font-medium underline hover:opacity-80"
              >
                {t('common.retry')}
              </button>
            </div>
          )}
          {filteredModels.length === 0 && !showStaleSelectedModel ? (
            <div className="px-2 py-3 text-[11px] text-muted">{t('chat.picker.noModelMatch')}</div>
          ) : (
            <>
              {showStaleSelectedModel && staleSelectedModel && renderRow(staleSelectedModel, true)}
              {filteredModels.map((model) => renderRow(model, false))}
            </>
          )}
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

  const triggerDisplayedEffort = effortMenus
    ? displayEffortForMenu(currentEffort, effectiveModel, effortMenus)
    : rememberedDisplayedEffort;
  const triggerButton = (
    <AgentRouteTrigger
      compact={compact}
      disabled={disabled}
      saving={saving}
      triggerClassName={triggerClassName}
      triggerTitle={triggerTitle}
      backend={backend}
      displayValue={displayValue}
      displayedAgent={displayedAgent}
      displayedAgentIsArchivedDirectConfigured={displayedAgentIsArchivedDirectConfigured}
      agentLocked={agentLocked}
      showSwitchModelShortcutHint={showSwitchModelShortcutHint}
      lockedModel={lockedModel}
      lockedModelLabel={lockedModelLabel}
      agentLabel={agentLabel}
      triggerLabel={triggerLabel}
      currentModel={currentModel}
      currentModelLabel={currentModelLabel}
      currentEffort={triggerDisplayedEffort}
      fastActive={fastActive}
      fastUnconfirmed={fastUnconfirmed}
    />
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
      const patch: AgentRoutePatch = { reasoning_effort: effort };
      const modelStaged = draftModel !== undefined || trimmedQuery.length > 0;
      if (keyboardNavActive && modelStaged && resolvedHighlightedModel && resolvedHighlightedModel !== currentModel) {
        patch.model = resolvedHighlightedModel;
      }
      setDraftModel(undefined);
      setDraftEffort(undefined);
      setKeyboardNavActive(false);
      applyPatch(patch);
    };
    const activeRawEffort = keyboardNavActive ? previewEffort : (currentEffort ?? null);
    const displayedEffort =
      refusedEffort !== null && activeRawEffort === refusedEffort
        ? refusedEffort
        : (matchedMenuEffort(activeRawEffort, effortLookupModel, effortOptions, effortMenus) ?? activeRawEffort);
    const srModelLabel = resolvedHighlightedModel ? modelOptionLabel(resolvedHighlightedModel, modelLabels) : null;
    const srEffortLabel = effortOptions.length > 0
      ? (displayedPreviewEffort ? effortLabel(displayedPreviewEffort) : defaultEffortLabel)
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
            const subtitleId = modelDisplayIds[model] ?? model;
            const active = staleSelected || model === currentModel;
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
                  {subtitleId !== label && (
                    <span className="whitespace-normal break-words font-mono text-[10px] leading-snug text-muted">{subtitleId}</span>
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
            {fastUnconfirmed && <FastUnconfirmedNote />}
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

  const columnsDisplayedEffort =
    refusedEffort !== null && currentEffort === refusedEffort
      ? refusedEffort
      : (matchedMenuEffort(currentEffort, effortLookupModel, effortOptions, effortMenus) ?? currentEffort);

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
            {modelListBody((model, staleSelected) => {
              const label = modelOptionLabel(model, modelLabels);
              const familyDisplayId = modelDisplayIds[model];
              return (
                <RouteItem
                  key={staleSelected ? `stale:${model}` : model}
                  active={staleSelected || model === currentModel}
                  disabled={!staleSelected && loadingModels}
                  data-model={model}
                  onClick={() => (staleSelected ? setOpen(false) : pickModel(model))}
                >
                  {familyDisplayId ? (
                    <span className="flex min-w-0 flex-1 flex-col text-left">
                      <span className="whitespace-normal break-words font-semibold leading-snug">
                        <ModelName label={label} />
                      </span>
                      {familyDisplayId !== label && (
                        <span className="whitespace-normal break-words font-mono text-[10px] leading-snug text-muted">{familyDisplayId}</span>
                      )}
                    </span>
                  ) : (
                    /* Full id always visible (wraps instead of truncating); the
                        provider/vendor prefix on OpenCode ids is de-emphasized so the
                        model name itself stands out. */
                    <span className="min-w-0 flex-1 whitespace-normal break-words text-left font-mono text-[11px] leading-snug">
                      <ModelName label={label} />
                    </span>
                  )}
                </RouteItem>
              );
            })}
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
                active={!currentEffort}
                disabled={loadingModels}
                onClick={() => applyPatch({ reasoning_effort: null })}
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
                    active={opt === columnsDisplayedEffort}
                    disabled={loadingModels}
                    onClick={() => applyPatch({ reasoning_effort: opt })}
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
