import React, { useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react';
import {
  ArrowLeft,
  ArrowRight,
  ArrowUpToLine,
  Download,
  ExternalLink,
  RefreshCw,
  Sliders,
  Terminal,
} from 'lucide-react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { useApi } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { BackendIcon } from '../visual';
import { InstallOutcome, type InstallOutcomeResult } from '../shared/InstallOutcome';
import { AssistantRow } from '../onboarding/AssistantRow';
import { BuiltinAssistantRow } from '../onboarding/BuiltinAssistantRow';
import { MoreAssistantsCard } from '../onboarding/MoreAssistantsCard';
import { useSetupModelChoice } from '../onboarding/useSetupModelChoice';
import { ASSISTANT_ORDER, FOLDED_ASSISTANTS, PRIMARY_ASSISTANTS, SETUP_LINEUP, type AssistantId } from '../onboarding/collaborationTimeline';
import '../onboarding/onboarding.css';
import type { BackendId } from '../visual';
import { BackendLifecycleChip, type BackendLifecycleVisual } from '../settings/BackendLifecycleChip';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { BackendConnectionDialog } from '../onboarding/BackendConnectionDialog';
import type { BackendConnectionState, BackendRuntimeInfo, CliStatus, CustomAssistant } from '@/context/ApiContext';
import { Badge } from '../ui/badge';
import { AddAssistantDialog } from '../settings/assistants/AddAssistantDialog';
import { AddAssistantEntryRow } from '../settings/assistants/AddAssistantEntryRow';
import { setConfigField } from '@/lib/configMutations';
import { isPersistedAssistantError } from '@/lib/customAssistants';
import { OpencodePermissionSetup } from '../settings/shared/OpencodePermissionSetup';
import { hubSupplyBlocks, modelHubEnabledFromConfig } from '../settings/models/featureFlags';
import type { SetupAction, SetupFlowState, SetupScreenHandle, SetupScreenId } from '../onboarding/setupFlow';
import {
  BUILTIN_BACKENDS, defaultCliForBackend, isBuiltinBackend, isNativeCliBackend, type AgentBackendId, type BuiltinBackend, type NativeCliBackend as RuntimeBackendId,
} from '@/lib/agentBackends';
import { useOpencodePermission } from '../settings/shared/useOpencodePermission';
import { Button } from '../ui/button';
import { DEFAULT_NATIVE_AGENT_STATE, NATIVE_CLI_BACKENDS, getBackendUiMeta } from '@/lib/agentBackends';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { MODEL_HUB_SETTINGS_PATH } from '../settings/models/modelHubRoutes';
import type { CollectionReadAuthority } from '../settings/models/collectionReadAuthority';
import { isModelHubBackend, type AgentChain, type AgentSupply, type ModelCandidate, type Source } from '../settings/models/types';
import { BackendModelPickerDialog } from '../settings/models/BackendModelPickerDialog';
import { chosenCandidate } from '../settings/models/backendCatalog';
import { routeRunnable } from '../onboarding/entryGate';
import type { AssistantRouteView } from '../onboarding/AssistantRow';
import { isBuiltinAgent } from '../onboarding/setupTargets';
import { modelsApi } from '../settings/models/modelsApi';
import { usableSource } from '../onboarding/providers/providerStage';

interface AgentDetectionProps {
  active?: boolean;
  ref?: React.Ref<SetupScreenHandle>;
  onActionChange?: (action: SetupAction) => void;
  data: any;
  onNext: (data: any) => void | Promise<void>;
  onBack?: (data?: { agents: Record<string, AgentState> }) => void;
  isPage?: boolean;
  onSave?: (data: { agents: Record<string, AgentState> }) => Promise<void> | void;
  flowState?: SetupFlowState;
  setFlowState?: React.Dispatch<React.SetStateAction<SetupFlowState>>;
  onNavigate?: (screen: SetupScreenId) => void;
  agentReads?: CollectionReadAuthority<AgentSupply[]>;
}

type AgentState = {
  enabled: boolean;
  cli_path: string;
  status?: CliStatus;
  detectedRuntime?: BackendRuntimeInfo;
};

/** Choosing a built-in assistant's model, a model its list already holds is as much a
 *  choice as one it does not: the pick only adds what is missing. So the picker is
 *  told nothing is listed, and every supplied model stays selectable. */
const NOTHING_LISTED: ReadonlySet<string> = new Set();

/**
 * The verdict of the latest settled enable write, and the intent that earned it.
 *
 * A write can finish with nobody reading the screen, and two reads can start at once
 * when the screen comes back. The intent is what makes the verdict answerable: only a
 * read asking the same question may report it, so a stale read can neither spend it
 * nor throw it away.
 */
type EnableReceipt = { intent: number; message: string };

/**
 * Whether this read answers for the outstanding verdict, or only reports it.
 *
 * Only an operation that succeeded at the same thing the verdict is about may spend
 * it: the card's own Retry, a provider connection that went through, an install that
 * worked. A dialog mounting, closing or being cancelled, a write-state notification
 * saying nothing is pending, an install or a read that failed — those are the
 * lifecycle talking, not an answer, and an apply failure the person has not dealt
 * with yet must still be there afterwards. An ordinary activation, detect or chip
 * refresh reports the verdict rather than replacing it with silence.
 */
type ConnectionRefresh = { acknowledge?: boolean };

const DEFAULT_AGENTS = DEFAULT_NATIVE_AGENT_STATE as Record<string, AgentState>;

// Backends with a dedicated provider config body (rendered in the wizard
// modal / the settings route). Mirrors ``BackendProviderConfig``'s switch —
// anything outside this set has no provider UI to configure.
const PROVIDER_BACKENDS: ReadonlySet<string> = new Set(NATIVE_CLI_BACKENDS);

const normalizeAgents = (source: any): Record<string, AgentState> => {
  const raw = source?.agents || {};
  return Object.fromEntries(
    Object.entries(DEFAULT_AGENTS).map(([name, fallback]) => {
      const next = raw?.[name] || {};
      return [
        name,
        {
          ...fallback,
          ...next,
          status: next.status || fallback.status,
        },
      ];
    })
  );
};

// ui/design: setup/assistants/default (the setup step's AI assistants screen).
// Each backend renders as a two-row card: a header row (icon, label, one-line
// description, status pill, enable switch) and an action row (configure
// provider / set up Allow / install). Detection runs automatically on mount —
// the user enables what they have and installs anything missing.
export const AgentDetection: React.FC<AgentDetectionProps> = ({ data, onNext, onBack, isPage = false, onSave, active = true, ref, onActionChange, onNavigate, agentReads }) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const navigate = useNavigate();
  const routeSurfaceActive = useRouteSurfaceActive();
  const modelHubEnabled = modelHubEnabledFromConfig(data);
  const [visited, setVisited] = useState(active);
  // Less-used CLI assistants (OpenCode; future ACP slot) start folded in a reversible
  // disclosure at the bottom of the grouped "Other assistants" container, while
  // primary assistants (Claude Code, Codex, Antigravity) stay immediately visible.
  const [moreShown, setMoreShown] = useState(false);
  const [customAssistantsSupported, setCustomAssistantsSupported] = useState(false);
  const [customAssistants, setCustomAssistants] = useState<CustomAssistant[]>([]);
  const [customDialog, setCustomDialog] = useState<{
    open: boolean;
    assistant: CustomAssistant | null;
  }>({ open: false, assistant: null });
  const customMountedRef = useRef(true);

  useEffect(() => {
    customMountedRef.current = true;
    return () => {
      customMountedRef.current = false;
    };
  }, []);

  const refreshCustomAssistants = useCallback(async () => {
    try {
      const res = await api.listCustomAssistants?.();
      if (!customMountedRef.current || !res) return;
      if (res.ok === true && Array.isArray(res.assistants)) {
        setCustomAssistantsSupported(true);
        setCustomAssistants(res.assistants);
      }
    } catch {
      // Keep the latest displayed state if the follow-up GET fails.
    }
  }, [api]);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    api
      .listCustomAssistants?.()
      .then((res) => {
        if (cancelled) return;
        const supported = res?.ok === true;
        setCustomAssistantsSupported(supported);
        setCustomAssistants(supported && Array.isArray(res.assistants) ? res.assistants : []);
      })
      .catch(() => {
        if (!cancelled) setCustomAssistantsSupported(false);
      });
    return () => {
      cancelled = true;
    };
  }, [active, api]);

  const handleToggleCustomAssistant = async (assistant: CustomAssistant, enabled: boolean) => {
    setCustomAssistants((prev) =>
      prev.map((item) => (item.id === assistant.id ? { ...item, enabled } : item)),
    );
    try {
      const res = await api.updateCustomAssistant(assistant.id, { enabled });
      if (res?.assistant) {
        setCustomAssistants((prev) =>
          prev.map((item) => (item.id === assistant.id ? res.assistant : item)),
        );
      }
    } catch (err) {
      if (isPersistedAssistantError(err)) {
        await refreshCustomAssistants();
        if (customMountedRef.current) {
          showToast(t('settings.backends.addAssistant.errors.persisted_reconcile_failed') as string, 'error');
        }
        return;
      }
      if (!customMountedRef.current) return;
      setCustomAssistants((prev) =>
        prev.map((item) => (item.id === assistant.id ? assistant : item)),
      );
      showToast(t('common.saveFailed') as string, 'error');
    }
  };
  const activation = useRef(0);
  const activeRef = useRef(active);
  useLayoutEffect(() => { activeRef.current = active; activation.current += 1; }, [active]);
  useEffect(() => { if (active) setVisited(true); }, [active]);
  const [agents, setAgents] = useState<Record<string, AgentState>>(normalizeAgents(data));
  const permission = useOpencodePermission({ autoFetchStatus: active });
  const [installingAgents, setInstallingAgents] = useState<Record<string, boolean>>({});
  // The last install or upgrade result per backend, failures included: it is
  // what the card keeps on screen once the toast has gone.
  const [installResults, setInstallResults] = useState<Record<string, InstallOutcomeResult | undefined>>({});
  const clearInstallResult = (name: string) =>
    setInstallResults((prev) => (prev[name] ? { ...prev, [name]: undefined } : prev));
  // Which backend's "Configure provider" modal is open (wizard mode only).
  const [providerModal, setProviderModal] = useState<{ backend: RuntimeBackendId; method: 'oauth' | 'api_key' } | null>(null);
  const canEditSetupRoute = Boolean(onNavigate && agentReads);
  const [routeRead, setRouteRead] = useState<{
    done: boolean;
    failed: boolean;
    confirmed: { epoch: number; token: number } | null;
    failure: { epoch: number; token: number } | null;
    chains: Partial<Record<AgentBackendId, AgentChain | null>>;
    models: Partial<Record<AgentBackendId, string | null>>;
    /** The card's own Agent, by name, where the store has one. */
    targets: Partial<Record<AgentBackendId, string | null>>;
    backendReads: Partial<Record<AgentBackendId, 'ready' | 'failed'>>;
    sources: Source[];
    supplies: AgentSupply[];
  }>({ done: false, failed: false, confirmed: null, failure: null, chains: {}, models: {}, targets: {}, backendReads: {}, sources: [], supplies: [] });
  const routeReadToken = useRef(0);
  const sharedRouteReady = () => active && activeRef.current && routeRead.done && !routeRead.failed
    && routeRead.confirmed?.epoch === activation.current
    && routeRead.confirmed?.token === routeReadToken.current;
  const sharedRouteFailed = () => active && activeRef.current && routeRead.failed
    && routeRead.failure?.epoch === activation.current
    && routeRead.failure?.token === routeReadToken.current;
  const routeTargetReady = (backend: AgentBackendId) => sharedRouteReady() && routeRead.backendReads[backend] === 'ready';
  const routeFailureCurrent = (backend: AgentBackendId) => active && activeRef.current && (
    sharedRouteFailed()
    || (sharedRouteReady() && routeRead.backendReads[backend] === 'failed'));
  // A card's model choice — its candidates, the write and both ways they go stale or
  // half-done — has one owner; see `useSetupModelChoice`. Route editing is not offered
  // here: a route's order and backups belong to Settings › Models.
  const choice = useSetupModelChoice({
    api, models: modelsApi, agentReads,
    epoch: () => activation.current,
    target: (backend) => routeRead.targets[backend],
    onSettled: (backend) => refreshRouteOwnership(backend),
  });
  const readOffer = choice.read;
  const readCardRoutes = useCallback(async (target?: AgentBackendId) => {
    if (!agentReads) return false;
    const token = ++routeReadToken.current;
    const epoch = activation.current;
    setRouteRead((current) => ({ ...current, done: false, failed: false, confirmed: null, failure: null }));
    try {
      const [supplyRead, listed, vibeAgents] = await Promise.all([
        agentReads.read(),
        modelsApi.listSources(),
        api.listVibeAgents({ cache: false, includeDisabled: true }),
      ]);
      if (supplyRead.kind !== 'current' || !vibeAgents.ok) throw new Error('Route inventory unreadable');
      const supplies = supplyRead.value;
      if (token !== routeReadToken.current || epoch !== activation.current) return false;
      setRouteRead({ done: true, failed: false, confirmed: { epoch, token }, failure: null,
        chains: {}, models: {}, targets: {}, backendReads: {}, sources: listed, supplies });
      const backendPromises = SETUP_LINEUP.map(async (backend) => {
        if (!isModelHubBackend(backend)) return true;
        try {
          const candidates = vibeAgents.agents.filter((row) => !row.archived && row.backend === backend)
            .sort((left, right) => {
              const rank = (name: string) => name === backend ? 0 : name === 'default' ? 1 : 2;
              return rank(left.name) - rank(right.name)
                || (left.name < right.name ? -1 : left.name > right.name ? 1 : 0);
            });
          let selected = null;
          for (const candidate of candidates) {
            const detail = await api.getVibeAgent(candidate.name, { cache: false });
            if (!detail.ok || !detail.agent) throw new Error('Agent detail unreadable');
            const current = detail.agent;
            if (current.name === candidate.name && current.backend === backend
              && !current.archived && isBuiltinAgent(current)) {
              selected = current;
              break;
            }
          }
          const model = selected?.model ?? null;
          const supply = supplies.find((row) => row.backend === backend);
          let chain: AgentChain | null = null;
          if (isModelHubBackend(backend) && supply?.mode === 'hub' && model) {
            const backendChains = await modelsApi.getAgentChains(backend);
            chain = backendChains.find((row) => row.model_id === model) ?? null;
          }
          if (token !== routeReadToken.current || epoch !== activation.current) return false;
          setRouteRead((current) => ({ ...current,
            models: { ...current.models, [backend]: model },
            chains: { ...current.chains, [backend]: chain },
            targets: { ...current.targets, [backend]: selected?.name ?? null },
            backendReads: { ...current.backendReads, [backend]: 'ready' },
          }));
          if (isBuiltinBackend(backend) && selected && !model) void readOffer(backend);
          return true;
        } catch {
          if (token !== routeReadToken.current || epoch !== activation.current) return false;
          setRouteRead((current) => ({ ...current,
            backendReads: { ...current.backendReads, [backend]: 'failed' },
          }));
          return false;
        }
      });
      return target ? backendPromises[SETUP_LINEUP.indexOf(target)]
        : Promise.all(backendPromises).then(() => true);
    } catch {
      if (token !== routeReadToken.current || epoch !== activation.current) return false;
      setRouteRead((current) => ({ ...current, done: true, failed: true, confirmed: null, failure: { epoch, token } }));
      return false;
    }
  }, [agentReads, api, readOffer]);
  useEffect(() => {
    if (!active || !modelHubEnabled || !canEditSetupRoute) return;
    void readCardRoutes();
  }, [active, modelHubEnabled, canEditSetupRoute, readCardRoutes]);
  const modelLabel = (hop: { source_id: string; model_id: string }): string => {
    const source = routeRead.sources.find((row) => row.id === hop.source_id);
    const model = source?.models?.find((row) => row.id === hop.model_id);
    return model?.display_name?.trim() || hop.model_id;
  };
  const routeViewFor = (backend: AgentBackendId): AssistantRouteView => {
    if (!canEditSetupRoute || !modelHubEnabled || !isModelHubBackend(backend)) return { kind: 'unavailable' };
    if (!routeTargetReady(backend)) return { kind: routeFailureCurrent(backend) ? 'failed' : 'pending' };
    if (!routeRead.models[backend]) return { kind: 'no-agent-model' };
    const chain = routeRead.chains[backend];
    const mine = chain?.chain[0] ?? null;
    return {
      kind: 'route',
      model: mine ? modelLabel(mine) : null,
      backups: Math.max(0, (chain?.chain.length ?? 0) - 1),
    };
  };
  const [connections, setConnections] = useState<Partial<Record<AgentBackendId, BackendConnectionState>>>({});
  const [connectionConfirmed, setConnectionConfirmed] = useState<Partial<Record<AgentBackendId, { epoch: number; token: number }>>>({});
  const [connectionPending, setConnectionPending] = useState<Partial<Record<AgentBackendId, boolean>>>({});
  const [connectionErrors, setConnectionErrors] = useState<Partial<Record<AgentBackendId, string>>>({});
  const [pendingWrites, setPendingWrites] = useState<Partial<Record<AgentBackendId, boolean>>>({});
  const [entering, setEntering] = useState(false);
  const [entryError, setEntryError] = useState('');
  const connectionTokens = useRef<Partial<Record<AgentBackendId, number>>>({});
  const previousRouteSurfaceActive = useRef(routeSurfaceActive);
  const enableQueue = useRef(Promise.resolve());
  const enableIntent = useRef<Partial<Record<AgentBackendId, number>>>({});
  const pendingEnable = useRef<Partial<Record<AgentBackendId, number>>>({});
  // What the latest settled write still owes this screen, held until someone who can
  // answer for it reports it — see EnableReceipt.
  const enableReceipt = useRef<Partial<Record<AgentBackendId, EnableReceipt>>>({});
  const confirmedConnectionMode = (backend: AgentBackendId) => {
    const confirmed = connectionConfirmed[backend];
    if (!active || !activeRef.current || connections[backend]?.ok !== true || connectionPending[backend]
      || confirmed?.epoch !== activation.current || confirmed.token !== connectionTokens.current[backend]) return undefined;
    return connections[backend]?.supply_mode ?? (!modelHubEnabled || !isModelHubBackend(backend) ? 'direct' : undefined);
  };
  const confirmedSupplyMode = (backend: AgentBackendId) => sharedRouteReady()
    ? routeRead.supplies.find((row) => row.backend === backend)?.mode
    : undefined;
  const installMode = (backend: RuntimeBackendId) => {
    const connection = confirmedConnectionMode(backend);
    const supply = confirmedSupplyMode(backend);
    return connection && supply && connection !== supply ? undefined : connection;
  };
  // One provider modal/reconciliation at a time; Configure and navigation stay
  // disabled until persisted fields and the subsequent detection reach agents.
  const [syncing, setSyncing] = useState(false);
  const [detectingAgents, setDetectingAgents] = useState<Record<string, boolean>>({});
  const [detectionErrors, setDetectionErrors] = useState<Record<string, string>>({});
  // The lifecycle the each card's chip derives, reported up so the card can draw
  // the action the pill offers — update or upgrade-in-flight — on its state row.
  const opencodeUpgrade = useRef<{ from: string; to: string } | undefined>(undefined);
  const [visuals, setVisuals] = useState<Partial<Record<string, BackendLifecycleVisual>>>({});
  const [refreshingAgents, setRefreshingAgents] = useState<Record<string, boolean>>({});
  const [chipRefresh, setChipRefresh] = useState<Record<string, number>>({});
  const pendingInstalls = useRef(new Set<string>());
  const detectionTokens = useRef<Record<string, number>>({});
  const needsInstall = (agent: AgentState) => agent.status === 'missing' || agent.status === 'broken';

  const refreshConnection = useCallback(async (name: AgentBackendId, { acknowledge = false }: ConnectionRefresh = {}) => {
    if (!activeRef.current || pendingEnable.current[name] !== undefined) return;
    const epoch = activation.current;
    const intent = enableIntent.current[name];
    const token = (connectionTokens.current[name] || 0) + 1;
    connectionTokens.current[name] = token;
    // Read the verdict, don't take it. Starting is not accepting: this read may turn
    // out to be stale, and it may be answering a different intent entirely — either
    // way the verdict has to still be there for the read that can report it.
    const receipt = enableReceipt.current[name];
    const owed = receipt && receipt.intent === intent ? receipt : undefined;
    const owns = () => epoch === activation.current && connectionTokens.current[name] === token && enableIntent.current[name] === intent;
    setConnectionPending((current) => ({ ...current, [name]: true }));
    // Nothing owed means nothing to say about the write, which is not the same as
    // saying it went fine: an ordinary refresh leaves a reported failure standing.
    if (owed) setConnectionErrors((current) => ({ ...current, [name]: owed.message }));
    try {
      const result = await api.getBackendConnection(name);
      if (!owns()) return;
      if (!result.ok) throw new Error(result.message || t('onboarding.connection.readFailed'));
      setConnections((current) => ({ ...current, [name]: result }));
      setConnectionConfirmed((current) => ({ ...current, [name]: { epoch, token } }));
      // Only a CLI assistant is detected, installed and switched; a built-in one is
      // always on and never enters that state.
      if (isNativeCliBackend(name)) {
        setAgents((current) => ({ ...current, [name]: { ...current[name], enabled: result.enabled } }));
      }
      // Spending the verdict takes all three: this read still owns the screen, the
      // caller is an operation that actually answers for it, and the verdict in hand
      // is the one that was there when the read began. A newer write that landed
      // meanwhile is still owed to whoever reads next.
      const retire = acknowledge && owed && enableReceipt.current[name] === owed;
      if (retire) delete enableReceipt.current[name];
      setConnectionErrors((current) => ({
        ...current,
        [name]: retire ? '' : owed?.message || '',
      }));
    } catch (error) {
      if (!owns()) return;
      setConnections((current) => ({ ...current, [name]: undefined }));
      // A read that also failed does not get to bury what the write reported, and it
      // answers for nothing: the apply failure is the original evidence, it is the one
      // the person can act on, and it stays owed until something actually settles it.
      setConnectionErrors((current) => ({ ...current, [name]: owed?.message || String(error) }));
    } finally {
      if (connectionTokens.current[name] === token) setConnectionPending((current) => ({ ...current, [name]: false }));
    }
  }, [api, t]);
  const refreshRouteOwnership = (name: AgentBackendId) => Promise.all([
    readCardRoutes(name), refreshConnection(name),
  ]).then(([routeReady]) => routeReady);
  // Being read again is one event with one owner, however it arrives: the shell
  // activates this screen, or the route surface it sits on comes back. In the shell both
  // happen in the same commit, so two effects would mean two refreshes — and neither of
  // them consumes the write verdict, so whichever one wins still reports it.
  useEffect(() => {
    const leftSurface = previousRouteSurfaceActive.current && !routeSurfaceActive;
    previousRouteSurfaceActive.current = routeSurfaceActive;
    // Returning also collects what a write settled while there was nobody to tell.
    if (!isPage && active && !leftSurface) for (const name of SETUP_LINEUP) {
      void refreshConnection(name);
    }
    // Leaving drops in-flight READS only. A queued enable intent is a write the person
    // already asked for; invalidating it here would strand `pendingEnable` behind a
    // completion whose intent check can never pass again.
    return () => { for (const name of SETUP_LINEUP) {
      connectionTokens.current[name] = (connectionTokens.current[name] || 0) + 1;
    } };
  }, [refreshConnection, isPage, active, routeSurfaceActive]);

  const isAnyInstalling = Object.values(installingAgents).some(Boolean);

  useEffect(() => {
    if (!active || (!onActionChange && !isPage && data.__onboardingDetected)) return;
    // The first showing adopts the parent snapshot, because Welcome may have finished
    // detection after this retained screen mounted. After that the screen owns its own
    // paths: the snapshot predates every install, provider write and probe made here, so
    // copying it back on re-entry would probe a binary nobody chose and report a backend
    // missing while the right path is the one persisted. `visited` is still false in the
    // render that activates the screen, which is exactly that first showing.
    const source = visited ? agents : normalizeAgents(data);
    if (!visited) {
      setAgents((previous) => Object.fromEntries(Object.entries(previous).map(([name, agent]) => [name, { ...agent, cli_path: source[name].cli_path }])));
    }
    void Promise.all(Object.entries(source).map(([name, agent]) => detect(name, agent.cli_path)));
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [active]);

  const detect = async (name: string, binary?: string) => {
    if (!activeRef.current) return;
    const epoch = activation.current;
    const token = (detectionTokens.current[name] || 0) + 1;
    detectionTokens.current[name] = token;
    setDetectingAgents((prev) => ({ ...prev, [name]: true }));
    setAgents((prev) => ({ ...prev, [name]: { ...prev[name], status: 'unknown', detectedRuntime: undefined } }));
    setDetectionErrors((prev) => ({ ...prev, [name]: '' }));
    try {
      const result = await api.detectCli(binary || defaultCliForBackend(name), name);
      if (epoch !== activation.current || detectionTokens.current[name] !== token) return;
      if (result.status === 'ok') {
        setInstallResults((prev) => {
          if (!prev[name] || prev[name].ok) return prev;
          const next = { ...prev };
          delete next[name];
          return next;
        });
      }
      if (!isPage) void refreshConnection(name as RuntimeBackendId);
      setAgents((prev) => ({
        ...prev,
        [name]: {
          ...prev[name],
          cli_path: result.path || prev[name].cli_path,
          status: result.status,
          detectedRuntime: result.runtime,
        },
      }));
    } catch (error) {
      if (epoch !== activation.current || detectionTokens.current[name] !== token) return;
      setDetectionErrors((prev) => ({ ...prev, [name]: String(error) }));
      setAgents((prev) => ({ ...prev, [name]: { ...prev[name], status: 'unknown' } }));
    } finally {
      if (detectionTokens.current[name] === token) setDetectingAgents((prev) => ({ ...prev, [name]: false }));
    }
  };

  const adoptObservation = (name: string, observation: BackendRuntimeInfo) => {
    if (!activeRef.current) return;
    setAgents((prev) => {
      if (observation.cli_path !== (prev[name].cli_path || defaultCliForBackend(name))) return prev;
      return { ...prev, [name]: { ...prev[name], cli_path: observation.resolved_path || prev[name].cli_path,
        status: observation.status || 'unknown', detectedRuntime: observation } };
    });
  };

  const detectAll = async () => {
    await Promise.all(Object.entries(agents).map(([name, agent]) => detect(name, agent.cli_path)));
  };

  // Re-read persisted config after the provider modal closes so runtime edits
  // made inside it (enabled / cli_path via useBackendRuntime) flow back into the
  // wizard's local ``agents`` state — otherwise handlePrimaryAction would save a
  // stale snapshot and clobber them. Then re-detect to refresh the status pill.
  const syncBackendFromConfig = async (name: string) => {
    setSyncing(true);
    let cliPath = agents[name]?.cli_path;
    try {
      const config = await api.getConfig();
      const saved = config?.agents?.[name];
      if (saved) {
        if (typeof saved.cli_path === 'string' && saved.cli_path) {
          cliPath = saved.cli_path;
        }
        // Spread the full persisted backend so provider-level fields the modal
        // may have changed (e.g. opencode default_provider) are
        // refreshed too — not just enabled / cli_path.
        const merged: AgentState = {
          ...agents[name],
          ...saved,
          cli_path: cliPath || agents[name].cli_path,
        };
        // ``enabled`` is owned by the live card toggle, never this async sync's
        // snapshot: closing the provider modal kicks off this sync, but the user
        // may flip the toggle before it resolves. Apply the *live* enable state
        // here so a just-flipped toggle is never reverted. Navigation consumes
        // the live row after detection, never this pre-detection snapshot.
        setAgents((prev) => ({
          ...prev,
          [name]: { ...prev[name], ...merged, enabled: prev[name].enabled },
        }));
      }
      await detect(name, cliPath);
    } catch {
      // Best-effort: fall back to whatever we already have.
    } finally {
      setSyncing(false);
    }
  };

  const toggle = (name: string, enabled: boolean) => {
    setAgents((prev) => ({ ...prev, [name]: { ...prev[name], enabled } }));
    if (isPage) return;
    const backend = name as RuntimeBackendId;
    const intent = (enableIntent.current[backend] || 0) + 1;
    enableIntent.current[backend] = intent;
    pendingEnable.current[backend] = intent;
    connectionTokens.current[backend] = (connectionTokens.current[backend] || 0) + 1;
    setConnectionPending((current) => ({ ...current, [backend]: true }));
    setConnections((current) => ({ ...current, [backend]: undefined }));
    // Persist each queued intent, but only the latest intent may publish state.
    enableQueue.current = enableQueue.current.then(async () => {
      let receiptError = '';
      try {
        const saved = await api.mutateConfig([setConfigField(['agents', backend, 'enabled'], enabled)]);
        const applied = saved?.agent_backend_runtime;
        if (applied && !applied.hot_reconciled && !applied.restart_scheduled && !applied.apply_on_next_start) {
          receiptError = applied.restart_code === 'restart_refused'
            ? t('settings.configRestartRefused')
            : applied.restart_error || applied.error || t('onboarding.connection.applyFailed');
        }
      } catch (error) { receiptError = String(error); }
      if (enableIntent.current[backend] !== intent) return;
      delete pendingEnable.current[backend];
      // Record the verdict before anyone is asked to read it, whether or not there is
      // anybody to tell. Two reads can start at once when the screen comes back, and
      // the one that loses the race used to take the message with it.
      enableReceipt.current[backend] = { intent, message: receiptError };
      // A screen the person has left may neither read nor publish; the verdict waits.
      if (!activeRef.current) return;
      // This uncached projection reads persisted enabled even after a rejected
      // write. Apply failure cannot roll back config that was already committed.
      await refreshConnection(backend);
      // The presence read is a follow-up to the write, not the write itself. It is also
      // the only thing in here that can reject, and this job is a link in the serial
      // queue: a rejection settles the queue rejected, so every toggle after it chains
      // onto a continuation that never runs and the person's next enable silently does
      // nothing. Its failure is reported where this screen already reports a read that
      // failed, and it does not bury what the write had to say.
      if (isModelHubBackend(backend)) {
        try {
          await agentReads?.refresh();
          if (modelHubEnabled && canEditSetupRoute) await readCardRoutes();
        } catch (error) {
          if (enableIntent.current[backend] !== intent) return;
          setConnectionErrors((current) => ({ ...current, [backend]: current[backend] || String(error) }));
        }
      }
    });
  };

  // The setup card draws the update action on the state row, beside the pill the
  // chip renders, while the chip still owns the probe and the write. Bumping
  // `chipRefresh` is what lets the chip re-probe a runtime the card's own button
  // changed, without the card duplicating the chip's lifecycle knowledge. The chip
  // reads as updating until that probe settles, so the button cannot re-arm on the
  // verdict from before the attempt, whatever the probe then finds.
  const upgradeAgent = async (name: string) => {
    setRefreshingAgents((current) => ({ ...current, [name]: true }));
    clearInstallResult(name);
    // The chip's own upgrade handler owns the toast contract for lifecycle
    // operations; the card's affordance is the same operation drawn on the state
    // row, so it settles failures the same way rather than swallowing them, and
    // `refreshingAgents` is handed to the chip as externally busy so its popover
    // cannot launch a second install against the same backend.
    let installedPath: string | null = null;
    let failure: InstallOutcomeResult | null = null;
    try {
      const upgrade = name === 'opencode' ? opencodeUpgrade.current : undefined;
      const result = upgrade ? await api.installAgent(name, upgrade) : await api.installAgent(name);
      if (result.ok) {
        showToast(t('backendLifecycle.upgradeSuccess'), 'success');
        const path = typeof result.path === 'string' && result.path ? result.path : null;
        if (path) setAgents((prev) => ({ ...prev, [name]: { ...prev[name], cli_path: path } }));
        installedPath = path;
      } else {
        failure = { ...result, message: result.message || t('backendLifecycle.upgradeFailed') };
        showToast(failure.message, 'error');
      }
    } catch (cause) {
      failure = { ok: false, message: String(cause), output: null };
      showToast(failure.message, 'error');
    }
    try {
      // Failed or not, the attempt may have replaced or removed the CLI:
      // the chip re-probes it and the card re-detects the file.
      setChipRefresh((current) => ({ ...current, [name]: (current[name] || 0) + 1 }));
      await detect(name, installedPath || agents[name]?.cli_path || defaultCliForBackend(name));
      // Detection retires a failed install once it finds the CLI; a failed upgrade
      // of a CLI that is still there stays on the card.
      if (failure) setInstallResults((prev) => ({ ...prev, [name]: failure }));
    } finally {
      setRefreshingAgents((current) => ({ ...current, [name]: false }));
    }
  };

  const installAgent = async (name: string, promisedEnable = false) => {
    if (pendingInstalls.current.has(name) || (isPage && isAnyInstalling)) return;
    const backend = name as RuntimeBackendId;
    const installEnableIntent = enableIntent.current[backend];
    const hubAtClick = promisedEnable && installMode(backend) === 'hub';
    pendingInstalls.current.add(name);

    setInstallingAgents((prev) => ({ ...prev, [name]: true }));
    clearInstallResult(name);

    let installed = false;
    try {
      const result = await api.installAgent(name);
      installed = result.ok;
      const installedPath = typeof result.path === 'string' && result.path ? result.path : null;
      setInstallResults((prev) => ({ ...prev, [name]: result }));
      if (result.ok) {
        if (installedPath) {
          setAgents((prev) => ({
            ...prev,
            [name]: { ...prev[name], cli_path: installedPath },
          }));
        }
        await detect(name, installedPath || agents[name]?.cli_path || defaultCliForBackend(name));
        if (!isPage && hubAtClick && !agents[name]?.enabled
          && enableIntent.current[backend] === installEnableIntent) {
          try {
            const current = await api.getBackendConnection(backend);
            if (current.ok && current.supply_mode === 'hub' && !current.enabled
              && enableIntent.current[backend] === installEnableIntent) toggle(name, true);
          } catch {
            // The connection refresh below reports an unreadable post-install state.
          }
        }
        if (isModelHubBackend(backend)) await agentReads?.refresh();
      }
    } catch (e) {
      setInstallResults((prev) => ({
        ...prev,
        [name]: { ok: false, message: String(e), output: null },
      }));
    } finally {
      pendingInstalls.current.delete(name);
      setInstallingAgents((prev) => ({ ...prev, [name]: false }));
      // An install that failed reports its own failure and answers for nothing else;
      // only one that worked replaces what the enable write had to say.
      if (!isPage) void refreshConnection(name as RuntimeBackendId, { acknowledge: installed });
    }
  };

  const [pickerFor, setPickerFor] = useState<AgentBackendId | null>(null);
  const supplyBlocks = hubSupplyBlocks(data);
  /** Opens the model picker for the card's own Agent, once the read that names it is current. */
  const openPicker = (name: AgentBackendId) => {
    if (!routeTargetReady(name) || !routeRead.targets[name]) return;
    setPickerFor(name);
  };
  /** Why a CLI card's last model choice did not stand, in the card's error slot. */
  const choiceError = (name: AgentBackendId) => {
    const failure = choice.failure(name);
    return failure ? t(failure.kind === 'failed' ? 'onboarding.setup.modelPickFailed' : 'onboarding.setup.suppliersChanged') : undefined;
  };
  // A built-in backend is ready when the server can route one of its Agents now — the
  // entry gate's own rule, read from the same named-Agent rows — so the card's Agent
  // and any other runnable Agent on it are judged alike.
  const builtinReady = (backend: BuiltinBackend) => {
    const supply = sharedRouteReady() ? routeRead.supplies.find((row) => row.backend === backend) : undefined;
    return !!supply?.named_agents?.some((row) => routeRunnable(supply, row.name) !== null)
      && !supplyBlocks.get(backend) && !choice.holds(backend)
      && !connectionPending[backend] && !connectionErrors[backend] && !!connections[backend]?.entry_eligible;
  };
  const builtinUnset = BUILTIN_BACKENDS.some((backend) => routeViewFor(backend).kind === 'no-agent-model');
  // A model choice that has not stood holds the whole entry, not only its own backend:
  // entering on another assistant would leave that one on a model nobody chose.
  const choiceHeld = SETUP_LINEUP.some((backend) => choice.holds(backend));

  const requiresSource = canEditSetupRoute && modelHubEnabled;
  const hasSource = sharedRouteReady() && routeRead.sources.some(usableSource);
  const needsSource = requiresSource && sharedRouteReady() && !hasSource;
  const sourceReadFailed = requiresSource && sharedRouteFailed();
  const sourceReadPending = requiresSource && !sharedRouteReady() && !sourceReadFailed;
  const readyBackends: AgentBackendId[] = [
    ...ASSISTANT_ORDER.filter((name) => agents[name].enabled && agents[name].status === 'ok'
      && !installingAgents[name] && !detectingAgents[name] && !connectionPending[name]
      && !pendingWrites[name] && !refreshingAgents[name] && !connectionErrors[name] && connections[name]?.entry_eligible),
    ...(isPage ? [] : BUILTIN_BACKENDS.filter(builtinReady)),
  ];
  const canContinue = isPage ? Object.values(agents).some((agent) => agent.enabled)
    : (!requiresSource || hasSource) && readyBackends.length > 0 && !choiceHeld;
  const actionBusy = syncing || entering || isAnyInstalling || SETUP_LINEUP.some((backend) => !!choice.picking(backend))
    || Object.values(pendingWrites).some(Boolean) || Object.values(refreshingAgents).some(Boolean);
  const primaryPending = useRef(false);
  const handlePrimaryAction = async () => {
    if (!active || !canContinue || actionBusy || primaryPending.current) return;
    primaryPending.current = true;
    if (isPage && onSave) { try { await onSave({ agents }); } finally { primaryPending.current = false; } return; }
    setEntering(true); setEntryError('');
    try {
      await enableQueue.current;
      await onNext({ agents, readyBackends });
    } catch (error) {
      setEntryError(String(error));
      // Completion rechecks the server. A refusal can contradict the inventory
      // this screen still holds, so recover from current evidence before retrying.
      if (requiresSource) void readCardRoutes();
    }
    finally { primaryPending.current = false; setEntering(false); }
  };


  useImperativeHandle(ref, () => ({ activate: () => { void handlePrimaryAction(); } }));
  // A layout effect, so the shell's action label lands in the same commit as the state
  // it describes: a passive publish would leave one render where the screen already
  // shows a settled state while the shared button still carries the previous label.
  useLayoutEffect(() => {
    if (active) onActionChange?.({ labelKey: entering ? 'onboarding.connection.connecting' : 'onboarding.connection.enter',
      disabled: !canContinue || actionBusy, busy: actionBusy, icon: entering ? 'spinner' : 'arrow-right' });
  }, [active, onActionChange, entering, canContinue, actionBusy]);

  // Only while the action is held. Once it lights up, the cards already say which
  // assistants are connected and the button says the rest; a caption repeating it is a
  // line of type under a settled screen. Held, it is the only place that says WHY the
  // button is grey — and the rescan goes with it, because the reason to rescan is a
  // CLI installed outside this window that the screen has not noticed yet.
  /* The whole-screen rescan: what answers 「I installed it in another window」. In the
     sentence rather than beside the action, so it reads as part of the explanation
     instead of a second control competing with the button. */
  const rescan = (
          <Button type="button" variant="link" size="xs" className="h-auto p-0"
            onClick={() => void detectAll()} disabled={isAnyInstalling || Object.values(detectingAgents).some(Boolean)}>
            <RefreshCw size={12} />{t('agentDetection.rescan')}
          </Button>
  );
  const hintSentence = canContinue ? null : (
        /* The sentence is what the eye lines up with the action below it, so the
           sentence is what gets centred. The rescan rides in the flanking column
           beside it — inside one centred line it pulled the sentence off the
           action's axis by half its own width. */
        <p className="onboarding-setup-hint-line text-muted">
          <span>{t(sourceReadPending ? 'onboarding.providers.actionChecking'
            : sourceReadFailed ? 'onboarding.connection.readFailed'
              : needsSource ? 'onboarding.connection.sourceRequired'
                : choiceHeld ? 'onboarding.connection.builtinChoiceHint'
                  : builtinUnset ? 'onboarding.connection.builtinModelHint' : 'onboarding.connection.entryHint',
          { name: getBackendUiMeta(BUILTIN_BACKENDS[0]).label })}</span>
          {needsSource ? (
            <Button type="button" variant="link" size="xs" className="h-auto p-0"
              disabled={actionBusy} onClick={() => onNavigate?.('providers')}>
              {t('onboarding.connection.addSource')}
            </Button>
          ) : sourceReadFailed ? (
            <Button type="button" variant="link" size="xs" className="h-auto p-0"
              disabled={actionBusy} onClick={() => void readCardRoutes()}>
              {t('common.retry')}
            </Button>
          ) : sourceReadPending ? null : rescan}
        </p>
  );
  const hintInner = (hintSentence || entryError) ? (<>
        {hintSentence}
        {entryError && <div role="alert" className="connection-error">{entryError} <Button variant="link" size="sm" disabled={!canContinue || actionBusy} onClick={() => void handlePrimaryAction()}>{t('common.retry')}</Button></div>}
  </>) : null;
  // OpenCode's tool-call permission is OpenCode's own state, so its card asks for it.
  // Granting permission succeeds at permission. It says nothing about whether enabling
  // the backend was persisted, so it reads the connection without spending a verdict
  // that is about something else.
  const opencodePermission = {
    required: permission.statusLoaded && !permission.permissionAllowed,
    pending: permission.state === 'loading',
    error: permission.state === 'error' ? permission.message : undefined,
    onAllow: () => void permission.setupPermission().then(() => refreshConnection('opencode')),
  };
  // In the shell, the readiness caption is a row of the assistants' own grid, under the
  // cards it explains — in flow, so it can never be drawn over a card. The row is there
  // even when it has nothing to say, so the cards do not move when it starts or stops
  // saying something. The standalone host keeps the footer it always had.
  const asideRow = onActionChange
    ? <div className="onboarding-setup-aside">{hintInner && <div className="onboarding-setup-hint">{hintInner}</div>}</div>
    : null;
  const asideNode = onActionChange ? null
    : (
      <div className="onboarding-setup-footer">
        <Button type="button" variant="brand" className="group onboarding-action-w onboarding-primary-action" onClick={() => void handlePrimaryAction()}
          disabled={!canContinue || actionBusy}>
          {t(entering ? 'onboarding.connection.connecting' : 'onboarding.connection.enter')}
          <ArrowRight size={16} className="motion-safe:transition-transform motion-safe:duration-180 motion-safe:group-hover:translate-x-1" />
        </Button>
        {/* The standalone host has no shell slot and no screen after it, so it keeps the
            rescan reachable even once the action has lit up. */}
        {hintInner ?? <p className="text-center text-xs text-muted">{rescan}</p>}
        {onBack && <Button type="button" variant="ghost" className="onboarding-action-w onboarding-back-action" disabled={syncing || entering} onClick={() => onBack({ agents })}><ArrowLeft size={14} />{t('common.back')}</Button>}
      </div>
    );
  // Page mode keeps the existing settings shell — render the inner content only
  const Inner = isPage ? (
    <>
      <div className="flex flex-col gap-3 rounded-xl border border-edge bg-surface px-4 py-3 sm:flex-row sm:items-center sm:justify-between shadow-elevation-0">
        <div className="min-w-0">
          <span className="text-[11px] font-semibold uppercase tracking-[0.12em] text-muted">
            {t('agentDetection.backendsLabel')}
          </span>
          <p className="mt-0.5 text-[12px] leading-snug text-muted">{t('agentDetection.detectedHelper')}</p>
        </div>
        <Button type="button" variant="secondary" size="sm" onClick={detectAll} className="shrink-0">
          <RefreshCw className="size-3.5" /> {t('agentDetection.rescan')}
        </Button>
      </div>

      <div className="flex flex-col gap-3">
        {Object.entries(agents).map(([name, agent]) => {
          const meta = getBackendUiMeta(name);
          const ready = agent.status === 'ok';
          const description = meta.descriptionKey ? t(meta.descriptionKey, { defaultValue: '' }) : '';
          // Supported backends can open the provider config regardless of
          // detection status — the modal's runtime card lets the user point at a
          // custom CLI path when auto-detection missed an installed binary.
          const canConfigure = PROVIDER_BACKENDS.has(name);
          return (
            <div
              key={name}
              className="flex flex-col gap-3.5 rounded-xl border border-edge bg-surface px-5 py-4 transition-colors shadow-elevation-0"
            >
              {/* Top row — identity + status + enable switch. */}
              <div className="flex items-center justify-between gap-3">
                <div className="flex min-w-0 flex-1 items-center gap-3">
                  <div className="flex size-9 shrink-0 items-center justify-center rounded-lg border border-edge bg-surface-2 shadow-elevation-0">
                    <BackendIcon backend={name as BackendId} size={18} variant="glyph" />
                  </div>
                  <div className="min-w-0">
                    <h3 className="text-[13px] font-semibold text-foreground">{meta.label}</h3>
                    {description && (
                      <p className="mt-0.5 truncate text-[11px] leading-snug text-muted">{description}</p>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-3">
                  <BackendLifecycleChip
                    name={name}
                    enabled={agent.enabled}
                    cliStatus={active ? agent.status || 'unknown' : 'unknown'}
                    cliPath={agent.cli_path}
                    detectedRuntime={active ? agent.detectedRuntime : undefined}
                    onChanged={async (info) => {
                      if (info?.observation) { adoptObservation(name, info.observation); return; }
                      // After a successful (re)install the chip hands back the
                      // path the installer landed at — adopt it before
                      // detecting, otherwise a stale ``agent.cli_path`` from
                      // this render keeps the row in a false ``missing`` state.
                      const installedPath = info?.installedPath || null;
                      if (installedPath) {
                        setAgents((prev) => ({
                          ...prev,
                          [name]: { ...prev[name], cli_path: installedPath },
                        }));
                      }
                      await detect(name, installedPath || agent.cli_path);
                    }}
                  />
                  <ToggleSwitch enabled={agent.enabled} onClick={() => toggle(name, !agent.enabled)} />
                </div>
              </div>

              {/* Action row — configure / set up Allow / install. */}
              <div className="flex flex-col gap-2">
                <div className="flex flex-wrap items-center gap-3">
                  {canConfigure &&
                    (isPage ? (
                      meta.settingsRoute && (
                        <Button asChild variant="secondary" size="sm">
                          <Link to={meta.settingsRoute}>
                            <Sliders className="size-3.5" />
                            {t('agentDetection.configureProvider')}
                            <ExternalLink className="size-3.5" />
                          </Link>
                        </Button>
                      )
                    ) : (
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        onClick={() => setProviderModal({ backend: name as RuntimeBackendId, method: 'oauth' })}
                        disabled={syncing}
                      >
                        <Sliders className="size-3.5" />
                        {t('agentDetection.configureProvider')}
                      </Button>
                    ))}

                  {name === 'opencode' && (
                    <OpencodePermissionSetup
                      cliReady={ready}
                      permissionAllowed={permission.permissionAllowed}
                      state={permission.state}
                      message={permission.message}
                      onSetup={() => void permission.setupPermission()}
                      className="w-full"
                    />
                  )}

                  {needsInstall(agent) && (
                    <>
                      <Button
                        type="button"
                        variant="brand-cyan"
                        size="sm"
                        onClick={() => installAgent(name)}
                        disabled={isAnyInstalling}
                      >
                        {installingAgents[name] ? (
                          <RefreshCw className="size-3.5 animate-spin" />
                        ) : (
                          <Download className="size-3.5" />
                        )}
                        {installingAgents[name]
                          ? t('agentDetection.installing')
                          : t(agent.status === 'broken' ? 'backendLifecycle.reinstall' : 'agentDetection.installAgentNamed', { name: meta.label })}
                      </Button>
                    </>
                  )}
                </div>

                {needsInstall(agent) && installResults[name] && (
                  <InstallOutcome result={installResults[name]} className="text-[11px]" />
                )}
              </div>
            </div>
          );
        })}
      </div>
    </>
  ) : null;

  const providerDialog = !isPage && providerModal && <BackendConnectionDialog
    key={`${providerModal.backend}:${providerModal.method}`} backend={providerModal.backend} method={providerModal.method}
    onClose={() => {
      const name = providerModal.backend;
      setProviderModal(null);
      void syncBackendFromConfig(name);
      // Closing is how the dialog leaves, not a result. Cancelled without writing
      // anything, it has answered for nothing the enable failure was about.
      void refreshConnection(name);
    }}
    onWriteState={(pending) => {
      const name = providerModal.backend;
      setPendingWrites((current) => ({ ...current, [name]: pending }));
      // "Nothing is pending" is the same notification whether a write succeeded,
      // failed or never happened; `onConnected` is the one that means it worked.
      if (!pending) void refreshConnection(name);
    }}
    onConnected={async () => { await refreshConnection(providerModal.backend, { acknowledge: true }); }} />;

  if (isPage) {
    return (
      <div className="flex flex-col gap-4">
        {Inner}
        <div className="flex justify-end">
          <Button variant="brand" size="default" onClick={() => void handlePrimaryAction()} disabled={!canContinue || syncing}>
            {t('common.save')}
          </Button>
        </div>
      </div>
    );
  }

  const renderAssistantRow = (name: AssistantId) => {
    const agent = agents[name];
    const result = installResults[name];
    const error = detectionErrors[name] ? { message: detectionErrors[name] }
      : result && !result.ok && result.message ? result : undefined;
    const connectionMode = confirmedConnectionMode(name);
    const supplyMode = confirmedSupplyMode(name);
    const ownershipConflict = !!connectionMode && !!supplyMode && connectionMode !== supplyMode;
    const mode = agent.status === 'missing' ? installMode(name)
      : ownershipConflict ? undefined
        : connectionMode ?? supplyMode;
    const hubRoute = mode === 'hub';
    return (
      <AssistantRow
        key={name}
        backend={name}
        status={agent.status || 'unknown'}
        installing={!!installingAgents[name]}
        detecting={!!detectingAgents[name]}
        error={error}
        onInstall={() => void installAgent(name, mode === 'hub' && agent.status === 'missing')}
        onDetect={() => void detect(name, agent.cli_path)}
        onConfigure={() => {
          if (!mode) return;
          if (hubRoute) {
            if (canEditSetupRoute) { openPicker(name); return; }
            navigate(MODEL_HUB_SETTINGS_PATH);
            return;
          }
          setProviderModal({ backend: name, method: 'oauth' });
        }}
        onAddKey={() => {
          // Offered only off Model Hub; a Hub row's one action is its model.
          if (mode && !hubRoute) setProviderModal({ backend: name, method: 'api_key' });
        }}
        connection={hubRoute
          ? 'hub'
          : mode === 'direct' && !connectionErrors[name] && connections[name]?.ready
            ? (connections[name]?.auth === 'external'
              ? 'external'
              : connections[name]?.auth === 'agent_platform'
                ? 'agent_platform'
                : connections[name]?.auth === 'subscription'
                  ? 'subscription'
                  : 'api_key')
            : undefined}
        hubManaged={hubRoute}
        enabled={agent.enabled}
        route={routeViewFor(name)}
        permission={name === 'opencode' ? opencodePermission : undefined}
        connectionPending={connectionPending[name] || !!choice.picking(name)}
        connectionError={connectionErrors[name] || connections[name]?.message}
        onRefreshConnection={() => void refreshConnection(name, { acknowledge: true })}
        routeError={canEditSetupRoute && modelHubEnabled && isModelHubBackend(name) && routeFailureCurrent(name)
          ? t('settings.models.routeDialog.fail.reconcileRead')
          : ownershipConflict ? t('onboarding.setup.ownershipChanged') : choiceError(name)}
        onRetryRoute={() => {
          if (ownershipConflict) void refreshRouteOwnership(name);
          else if (choice.failure(name)?.kind === 'failed') choice.retry(name);
          else void readCardRoutes(name);
        }}
        configuringDisabled={!mode || syncing || pendingWrites[name] || !!refreshingAgents[name] || !!connectionPending[name]
          || (hubRoute && canEditSetupRoute && (!routeTargetReady(name) || supplyMode !== 'hub'))
          || (hubRoute
            ? agent.status !== 'ok'
            : !agent.enabled || agent.status !== 'ok')}
        enabledControl={
          <ToggleSwitch
            variant="onboarding"
            enabled={agent.enabled}
            label={t('onboarding.setup.enableNamed', { name: getBackendUiMeta(name).label })}
            onClick={() => toggle(name, !agent.enabled)}
          />
        }
        lifecycle={
          <BackendLifecycleChip
            name={name}
            enabled={agent.enabled}
            cliStatus={active ? agent.status || 'unknown' : 'unknown'}
            cliPath={agent.cli_path}
            detectedRuntime={active ? agent.detectedRuntime : undefined}
            readyLabel={t('onboarding.setup.enabled')}
            disabledLabel={t('onboarding.setup.notEnabled')}
            refreshKey={chipRefresh[name]}
            externallyBusy={!!refreshingAgents[name] || !!pendingWrites[name]}
            popoverAlign="left"
            onVisual={(visual, upgrade) => {
              if (name === 'opencode') opencodeUpgrade.current = upgrade;
              setVisuals((current) => (current[name] === visual ? current : { ...current, [name]: visual }));
            }}
            onOperationChange={(pending) => {
              setPendingWrites((current) => ({ ...current, [name]: pending }));
              if (!pending) void refreshConnection(name);
            }}
            onChanged={async (info) => {
              if (info?.observation) { adoptObservation(name, info.observation); return; }
              clearInstallResult(name);
              const installedPath = info?.installedPath || agent.cli_path;
              setAgents((previous) => ({ ...previous, [name]: { ...previous[name], cli_path: installedPath } }));
              await detect(name, installedPath);
            }}
          />
        }
        upgrade={agent.status === 'ok' && (visuals[name] === 'update' || visuals[name] === 'updating' || refreshingAgents[name]) ? (
          <Button
            type="button"
            variant="secondary"
            className="onboarding-row-action onboarding-life-action"
            onClick={() => void upgradeAgent(name)}
            disabled={refreshingAgents[name] || visuals[name] === 'updating' || !!installingAgents[name]}
          >
            {refreshingAgents[name] || visuals[name] === 'updating'
              ? <RefreshCw size={13} className="motion-safe:animate-spin" />
              : <ArrowUpToLine size={13} />}
            <span>
              {t(refreshingAgents[name] || visuals[name] === 'updating'
                ? 'backendLifecycle.upgrading'
                : 'backendLifecycle.upgradeNow')}
            </span>
          </Button>
        ) : undefined}
      />
    );
  };

  const foldedAssistantState = (name: AssistantId) => {
    const result = installResults[name];
    return detectionErrors[name] || (result && !result.ok) || (agents[name].enabled && (connectionErrors[name] || connections[name]?.message))
      ? 'attention'
      : agents[name].enabled
        ? 'enabled'
        : 'notEnabled';
  };

  return (
    <div className="onboarding-setup">
      <header className="onboarding-heading">
        <h1 tabIndex={-1} className="text-balance">{t('onboarding.setup.title')}</h1>
        <p className="text-balance">{t('onboarding.setup.subtitle')}</p>
      </header>
      <div className="onboarding-stage">
        <div className="onboarding-assistants">
          <div className="onboarding-assistants-list">
            {BUILTIN_BACKENDS.map((name) => (
              <BuiltinAssistantRow
                key={name}
                backend={name}
                route={routeViewFor(name)}
                block={supplyBlocks.get(name)}
                offer={choice.offer(name)}
                picking={choice.picking(name)}
                failure={choice.failure(name)}
                onRetryChoice={() => choice.retry(name)}
                connectionPending={connectionPending[name]}
                connectionError={connectionErrors[name] || connections[name]?.message}
                onRefreshConnection={() => void refreshConnection(name, { acknowledge: true })}
                routeError={canEditSetupRoute && modelHubEnabled && routeFailureCurrent(name)
                  ? t('settings.models.routeDialog.fail.reconcileRead') : undefined}
                onRetryRoute={() => void readCardRoutes(name)}
                configuringDisabled={syncing || !canEditSetupRoute || !routeTargetReady(name)}
                onConfigure={() => openPicker(name)}
                onPick={(candidate: ModelCandidate) => void choice.choose(name, chosenCandidate(candidate))}
                onAllModels={() => setPickerFor(name)}
                onRetryOffer={() => void readOffer(name)}
              />
            ))}

            <div className="onboarding-assistants-section">
              <div className="onboarding-assistants-section-head">
                <span>{t('onboarding.setup.otherAssistantsHeading')}</span>
              </div>
              <div className="onboarding-assistants-group">
                {PRIMARY_ASSISTANTS.map(renderAssistantRow)}
                {FOLDED_ASSISTANTS.length > 0 && (
                  <MoreAssistantsCard
                    backends={FOLDED_ASSISTANTS}
                    expanded={moreShown}
                    onToggle={() => setMoreShown((open) => !open)}
                    state={foldedAssistantState}
                  >
                    {FOLDED_ASSISTANTS.map(renderAssistantRow)}
                    {customAssistantsSupported && (
                      <>
                        {customAssistants.map((assistant) => (
                          <div
                            key={assistant.id}
                            className="onboarding-assistant onboarding-assistant-row"
                            data-custom-assistant={assistant.id}
                            data-enabled={assistant.enabled}
                          >
                            <div className="onboarding-card-identity onboarding-row-main">
                              <span
                                className="onboarding-card-logo inline-flex items-center justify-center rounded-md bg-cyan-soft text-cyan-ink"
                                aria-hidden="true"
                              >
                                <Terminal size={15} />
                              </span>
                              <div className="onboarding-row-meta">
                                <div className="onboarding-assistant-headline">
                                  <h3 className="onboarding-card-name">{assistant.name}</h3>
                                  <span className="onboarding-assistant-state">
                                    <Badge variant={assistant.enabled ? 'success' : 'secondary'}>
                                      <span
                                        className={
                                          assistant.enabled
                                            ? 'size-1.5 rounded-full bg-mint'
                                            : 'size-1.5 rounded-full bg-muted/60'
                                        }
                                      />
                                      {t(assistant.enabled ? 'onboarding.setup.enabled' : 'onboarding.setup.notEnabled')}
                                    </Badge>
                                  </span>
                                </div>
                                <p className="onboarding-assistant-note font-mono">{assistant.command}</p>
                              </div>
                              <div className="onboarding-assistant-enable">
                                <ToggleSwitch
                                  variant="onboarding"
                                  enabled={assistant.enabled}
                                  label={t('onboarding.setup.enableNamed', { name: assistant.name }) as string}
                                  onClick={() => void handleToggleCustomAssistant(assistant, !assistant.enabled)}
                                />
                              </div>
                            </div>
                          </div>
                        ))}
                        <AddAssistantEntryRow
                          surface="setup"
                          onAdd={() => setCustomDialog({ open: true, assistant: null })}
                        />
                      </>
                    )}
                  </MoreAssistantsCard>
                )}
              </div>
            </div>

            {asideRow}
          </div>
        </div>
      </div>
      {providerDialog}
      {pickerFor && isModelHubBackend(pickerFor) && (
        <BackendModelPickerDialog open backend={pickerFor} listedIds={NOTHING_LISTED} choose="one" suppliedOnly
          onCancel={() => setPickerFor(null)}
          onAdd={(chosen) => {
            const backend = pickerFor;
            setPickerFor(null);
            if (chosen[0]) void choice.choose(backend, chosen[0]);
          }} />
      )}
      {customAssistantsSupported && (
        <AddAssistantDialog
          open={customDialog.open}
          assistant={customDialog.assistant}
          onClose={() => setCustomDialog((prev) => ({ ...prev, open: false }))}
          onSaved={(saved) => {
            setCustomAssistants((prev) => {
              const exists = prev.some((item) => item.id === saved.id);
              return exists
                ? prev.map((item) => (item.id === saved.id ? saved : item))
                : [...prev, saved];
            });
          }}
          onRemoved={(id) => {
            setCustomAssistants((prev) => prev.filter((item) => item.id !== id));
          }}
          onRefresh={refreshCustomAssistants}
        />
      )}
      {asideNode}
    </div>
  );
};
