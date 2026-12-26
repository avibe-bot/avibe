// Container for 智能 (Intelligence): owns all reads, capability gates,
// monotonic read states (never reverting to skeleton or "all well" on retries),
// Settings-overlay return refreshes, visibility-scoped polling, 5-second event
// coalescing, order holding, and navigation.
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';

import { MODEL_HUB_SETTINGS_PATH } from '@/components/settings/models/modelHubRoutes';
import { ApiCallError, modelsApi } from '@/components/settings/models/modelsApi';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import { useApi } from '@/context/ApiContext';
import { useBotOrderHold, useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { ModelBotStatus, VibeAgentBrief } from '@/lib/apiClient/types';
import { botSessionPath, liveBotAgentNames } from '@/lib/bots';
import { onPageReactivated } from '@/lib/pageActivity';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { isSettingsRoutePath, settingsOverlayContinuationState } from '@/lib/settingsOverlay';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useRememberedModelLabels } from '@/lib/modelLabelMemory';
import { useVisibleNow } from '@/lib/useVisibleNow';
import { LazyGlobalPromptsDialog } from '@/components/workbench/LazyGlobalPromptsDialog';

import {
  deriveBalanceRows,
  deriveGatewaySummary,
  deriveIntelligenceSubtitle,
  derivePartnerRows,
  deriveQuotaRows,
  type IntelligencePartnerRow,
} from './intelligenceState';
import { IntelligencePageView, type IntelligenceSectionStatus } from './IntelligencePageView';

const VISIBLE_POLL_MS = 60_000;
const SOURCES_QUOTA_POLL_MS = 5 * 60_000;
const OPTIONAL_WAIT_MS = 1_500;
const EVENT_COALESCE_MS = 5_000;
const PENDING_REREAD_MS = 2_000;
const MAX_PENDING_REREADS = 6;

/**
 * Monotonic read state distinguishing "never read" (`!settled`) from "read once,
 * last try failed" (`everOk && failed`) and "first read failed" (`settled && !everOk && failed`).
 * Starting a retry (`beginSettledRead`) never clears `settled`, `failed`, or `data`, so
 * retries neither flash back to the skeleton nor falsely claim "all have a model".
 */
type SettledRead<T> = {
  settled: boolean;
  everOk: boolean;
  data: T | null;
  failed: boolean;
  fetchedAtMs: number | null;
  refreshing: boolean;
  /** Increments on every settled response (success or failure), used to arm pending rereads cleanly. */
  settledCount: number;
};

const initialSettledRead = <T,>(enabled: boolean): SettledRead<T> => ({
  settled: !enabled,
  everOk: false,
  data: null,
  failed: false,
  fetchedAtMs: null,
  refreshing: false,
  settledCount: 0,
});

const beginSettledRead = <T,>(prev: SettledRead<T>): SettledRead<T> => ({
  ...prev,
  refreshing: true,
});

const succeedSettledRead = <T,>(prev: SettledRead<T>, data: T, atMs: number): SettledRead<T> => ({
  settled: true,
  everOk: true,
  data,
  failed: false,
  fetchedAtMs: atMs,
  refreshing: false,
  settledCount: prev.settledCount + 1,
});

const failSettledRead = <T,>(prev: SettledRead<T>): SettledRead<T> => ({
  ...prev,
  settled: true,
  failed: true,
  refreshing: false,
  settledCount: prev.settledCount + 1,
});

export interface IntelligencePageProps {
  /** Override desktop/phone layout detection (defaults to `useIsDesktop()`). */
  wide?: boolean;
  /** Optional phone strip rendered above the header (e.g. CapabilityTabs). */
  topSlot?: ReactNode;
  /** Selected partner handle on desktop; marks its row selected. */
  selectedHandle?: string | null;
  /** Desktop right-column detail panel (e.g. AgentDetailPanel); replaces quota/balance/gateway while open. */
  detail?: ReactNode;
  /** Override partner selection handler (P5 wires desktop `?agent=` here). */
  onSelectPartner?: (partner: IntelligencePartnerRow) => void;
}

function keepRowOrder<T extends { id: string }>(
  rows: readonly T[],
  heldIds: readonly string[] | null,
): T[] {
  if (!heldIds || heldIds.length === 0) return [...rows];
  const place = new Map(heldIds.map((id, index) => [id, index]));
  return [...rows].sort((a, b) => (place.get(a.id) ?? heldIds.length) - (place.get(b.id) ?? heldIds.length));
}

function isDocumentVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState === 'visible';
}

/**
 * Coalesces event-driven reads: at most one call per `windowMs`, the last event
 * in a burst always followed by one trailing call, none while hidden, and one on
 * returning visible if any event arrived while hidden.
 */
function createEventCoalescer(run: () => void, windowMs: number) {
  let lastRunAt = -Infinity;
  let pending = false;
  let timer: number | undefined;

  const fire = () => {
    window.clearTimeout(timer);
    timer = undefined;
    pending = false;
    lastRunAt = Date.now();
    run();
  };

  const trigger = () => {
    if (!isDocumentVisible()) {
      pending = true;
      return;
    }
    const elapsed = Date.now() - lastRunAt;
    if (elapsed >= windowMs) {
      fire();
      return;
    }
    pending = true;
    if (timer === undefined) {
      timer = window.setTimeout(() => {
        timer = undefined;
        if (!pending || !isDocumentVisible()) return;
        fire();
      }, Math.max(0, windowMs - elapsed));
    }
  };

  const flushIfPending = () => {
    if (!pending || !isDocumentVisible()) return;
    fire();
  };

  const dispose = () => {
    window.clearTimeout(timer);
    timer = undefined;
    pending = false;
  };

  return { trigger, flushIfPending, dispose };
}

export function IntelligencePage({
  wide: wideOverride,
  topSlot,
  selectedHandle = null,
  detail,
  onSelectPartner,
}: IntelligencePageProps) {
  const api = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const routeSurfaceActive = useRouteSurfaceActive();
  const isDesktop = useIsDesktop();
  const wide = wideOverride ?? isDesktop;
  const now = useVisibleNow(30_000);

  const { capabilities } = useInstanceAuthorization();
  const {
    bots,
    loaded: botsLoaded,
    listed: botsListed,
    canManage: canManageBots,
    displayName: botDisplayName,
    openProfile: openBotProfile,
  } = useBots();

  const canReadModels = capabilities.can_manage_instance;
  const canReadRunning = capabilities.can_use_agents;
  const canReadTemplates = capabilities.can_manage_agents || capabilities.can_use_agents;

  const [showGlobalPrompts, setShowGlobalPrompts] = useState(false);
  const [pointerHeld, setPointerHeld] = useState(false);
  const [heldQuotaOrder, setHeldQuotaOrder] = useState<string[] | null>(null);
  const [heldBalanceOrder, setHeldBalanceOrder] = useState<string[] | null>(null);
  useBotOrderHold(pointerHeld);

  // ── Monotonic read states ───────────────────────────────────────────

  const [sourcesState, setSourcesState] = useState<SettledRead<Source[]>>(() =>
    initialSettledRead(canReadModels),
  );
  const [quotaState, setQuotaState] = useState<SettledRead<QuotaSummary>>(() =>
    initialSettledRead(canReadModels),
  );
  const [modelBotsState, setModelBotsState] = useState<SettledRead<ModelBotStatus[]>>(() =>
    initialSettledRead(canReadModels),
  );
  const [balanceState, setBalanceState] = useState<SettledRead<BalanceSummary | null>>(() =>
    initialSettledRead(canReadModels),
  );
  const [runningCount, setRunningCount] = useState<number | null>(null);
  const [runningLoaded, setRunningLoaded] = useState(!canReadRunning);
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [templatesLoaded, setTemplatesLoaded] = useState(!canReadTemplates);
  const [templatesUnread, setTemplatesUnread] = useState(false);
  const templatesLoadedRef = useRef(!canReadTemplates);

  // Wait up to 1.5 s on first open for quota & balance before painting placeholders
  // so fast cached answers land with zero layout jump and slow reads never push doors down.
  const [optionalWaitElapsed, setOptionalWaitElapsed] = useState(!canReadModels);
  useEffect(() => {
    if (!canReadModels) return undefined;
    const timer = window.setTimeout(() => {
      setOptionalWaitElapsed(true);
    }, OPTIONAL_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [canReadModels]);

  const aliveRef = useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const sourcesSeqRef = useRef(0);
  const quotaSeqRef = useRef(0);
  const modelBotsSeqRef = useRef(0);
  const balanceSeqRef = useRef(0);
  const runningSeqRef = useRef(0);
  const templatesSeqRef = useRef(0);

  const readSources = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++sourcesSeqRef.current;
    setSourcesState(beginSettledRead);
    try {
      const list = await modelsApi.listSources();
      if (!aliveRef.current || seq !== sourcesSeqRef.current) return;
      setSourcesState((prev) => succeedSettledRead(prev, list, Date.now()));
    } catch {
      if (!aliveRef.current || seq !== sourcesSeqRef.current) return;
      setSourcesState(failSettledRead);
    }
  }, [canReadModels]);

  const readQuota = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++quotaSeqRef.current;
    setQuotaState(beginSettledRead);
    try {
      const summary = await modelsApi.getQuota();
      if (!aliveRef.current || seq !== quotaSeqRef.current) return;
      setQuotaState((prev) => succeedSettledRead(prev, summary, Date.now()));
    } catch {
      if (!aliveRef.current || seq !== quotaSeqRef.current) return;
      setQuotaState(failSettledRead);
    }
  }, [canReadModels]);

  const readModelBots = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++modelBotsSeqRef.current;
    setModelBotsState(beginSettledRead);
    try {
      const result = await api.getModelBots();
      if (!aliveRef.current || seq !== modelBotsSeqRef.current) return;
      if (!result.available) {
        // 404: endpoint not on server yet -> mark settled & failed (unknown status, never skeleton again).
        setModelBotsState(failSettledRead);
        return;
      }
      setModelBotsState((prev) => succeedSettledRead(prev, result.bots, Date.now()));
    } catch {
      if (!aliveRef.current || seq !== modelBotsSeqRef.current) return;
      setModelBotsState(failSettledRead);
    }
  }, [api, canReadModels]);

  const readBalance = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++balanceSeqRef.current;
    setBalanceState(beginSettledRead);
    try {
      const summary = await modelsApi.getBalance();
      if (!aliveRef.current || seq !== balanceSeqRef.current) return;
      setBalanceState((prev) => succeedSettledRead(prev, summary, Date.now()));
    } catch (error) {
      if (!aliveRef.current || seq !== balanceSeqRef.current) return;
      if (error instanceof ApiCallError && error.responseStatus === 404) {
        // 404: balance endpoint absent on older server -> omit balance section cleanly.
        setBalanceState((prev) => succeedSettledRead(prev, null, Date.now()));
        return;
      }
      setBalanceState(failSettledRead);
    }
  }, [canReadModels]);

  const readRunning = useCallback(async () => {
    if (!canReadRunning) return;
    const seq = ++runningSeqRef.current;
    try {
      const result = await api.getRunningAgents();
      if (!aliveRef.current || seq !== runningSeqRef.current) return;
      if (result.ok && result.counts) {
        // Spec running #1: only active ("运行中") sessions; idle and orphan do not count.
        setRunningCount(result.counts.active ?? 0);
      } else {
        setRunningCount(null);
      }
      setRunningLoaded(true);
    } catch {
      if (!aliveRef.current || seq !== runningSeqRef.current) return;
      setRunningCount(null);
      setRunningLoaded(true);
    }
  }, [api, canReadRunning]);

  const readTemplates = useCallback(async () => {
    if (!canReadTemplates) return;
    const seq = ++templatesSeqRef.current;
    try {
      const result = await api.listVibeAgents({ includeDisabled: true, cache: false });
      if (!aliveRef.current || seq !== templatesSeqRef.current) return;
      if (result.ok && Array.isArray(result.agents)) {
        setAgents(result.agents);
        setTemplatesUnread(false);
      } else if (!templatesLoadedRef.current) {
        setTemplatesUnread(true);
      }
      templatesLoadedRef.current = true;
      setTemplatesLoaded(true);
    } catch {
      if (!aliveRef.current || seq !== templatesSeqRef.current) return;
      if (!templatesLoadedRef.current) {
        setTemplatesUnread(true);
      }
      templatesLoadedRef.current = true;
      setTemplatesLoaded(true);
    }
  }, [api, canReadTemplates]);

  // After a relay top-up, `/api/models/bots` can keep reporting balance exhausted
  // until balance is read again; always read balance first, then bots.
  const readBalanceThenBots = useCallback(async () => {
    if (!canReadModels) return;
    await readBalance();
    if (!aliveRef.current) return;
    await readModelBots();
  }, [canReadModels, readBalance, readModelBots]);

  const refreshAllOnReturn = useCallback(() => {
    if (canReadModels) {
      void readSources();
      void readQuota();
      void readBalanceThenBots();
    }
    if (canReadRunning) void readRunning();
    if (canReadTemplates) void readTemplates();
  }, [
    canReadModels,
    canReadRunning,
    canReadTemplates,
    readBalanceThenBots,
    readQuota,
    readRunning,
    readSources,
    readTemplates,
  ]);

  // ── Initial reads on open ───────────────────────────────────────────

  useEffect(() => {
    if (!canReadModels) return undefined;
    let active = true;
    void Promise.resolve().then(() => {
      if (!active) return;
      void readSources();
      void readQuota();
      void readBalance();
      void readModelBots();
    });
    return () => {
      active = false;
    };
  }, [canReadModels, readSources, readQuota, readModelBots, readBalance]);

  useEffect(() => {
    if (!canReadRunning) return undefined;
    let active = true;
    void Promise.resolve().then(() => {
      if (!active) return;
      void readRunning();
    });
    return () => {
      active = false;
    };
  }, [canReadRunning, readRunning]);

  useEffect(() => {
    if (!canReadTemplates) return undefined;
    let active = true;
    void Promise.resolve().then(() => {
      if (!active) return;
      void readTemplates();
    });
    return () => {
      active = false;
    };
  }, [canReadTemplates, readTemplates]);

  // ── Refresh when Settings closes over this mounted page ─────────────

  const prevSurfaceActiveRef = useRef(routeSurfaceActive);
  useEffect(() => {
    const prev = prevSurfaceActiveRef.current;
    prevSurfaceActiveRef.current = routeSurfaceActive;
    if (!prev && routeSurfaceActive) {
      let active = true;
      void Promise.resolve().then(() => {
        if (active) refreshAllOnReturn();
      });
      return () => {
        active = false;
      };
    }
    return undefined;
  }, [routeSurfaceActive, refreshAllOnReturn]);

  // Fallback when returning from standalone `/settings/...` navigation (no overlay).
  const prevPathnameRef = useRef(location.pathname);
  useEffect(() => {
    const prev = prevPathnameRef.current;
    prevPathnameRef.current = location.pathname;
    if (isSettingsRoutePath(prev) && !isSettingsRoutePath(location.pathname)) {
      let active = true;
      void Promise.resolve().then(() => {
        if (active) refreshAllOnReturn();
      });
      return () => {
        active = false;
      };
    }
    return undefined;
  }, [location.pathname, refreshAllOnReturn]);

  // ── Visible-only polling (60s balance->bots + running; 5m sources + quota) ─

  useEffect(() => {
    if (!routeSurfaceActive) return undefined;
    if (!canReadModels && !canReadRunning && !canReadTemplates) return undefined;

    let fastTimer: number | undefined;
    let slowTimer: number | undefined;

    const armFast = () => {
      window.clearTimeout(fastTimer);
      if (!isDocumentVisible()) return;
      fastTimer = window.setTimeout(() => {
        if (!isDocumentVisible()) return;
        if (canReadModels) void readBalanceThenBots();
        if (canReadRunning) void readRunning();
        armFast();
      }, VISIBLE_POLL_MS);
    };

    const armSlow = () => {
      window.clearTimeout(slowTimer);
      if (!canReadModels || !isDocumentVisible()) return;
      slowTimer = window.setTimeout(() => {
        if (!isDocumentVisible()) return;
        void readSources();
        void readQuota();
        armSlow();
      }, SOURCES_QUOTA_POLL_MS);
    };

    armFast();
    armSlow();

    const onVisibility = () => {
      if (isDocumentVisible()) {
        armFast();
        armSlow();
      } else {
        window.clearTimeout(fastTimer);
        window.clearTimeout(slowTimer);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);

    const stopReactivation = onPageReactivated(() => {
      refreshAllOnReturn();
      armFast();
      armSlow();
    });

    return () => {
      window.clearTimeout(fastTimer);
      window.clearTimeout(slowTimer);
      document.removeEventListener('visibilitychange', onVisibility);
      stopReactivation();
    };
  }, [
    routeSurfaceActive,
    canReadModels,
    canReadRunning,
    canReadTemplates,
    readBalanceThenBots,
    readQuota,
    readRunning,
    readSources,
    refreshAllOnReturn,
  ]);

  // ── Short pending rereads for quota & balance while visible (capped at 6) ─

  const quotaPending =
    !quotaState.failed && (quotaState.data?.pending?.length ?? 0) > 0;
  const quotaPendingAttemptsRef = useRef(0);
  useEffect(() => {
    if (!canReadModels || !routeSurfaceActive || !quotaState.settled || quotaState.refreshing) {
      return undefined;
    }
    if (!quotaPending) {
      quotaPendingAttemptsRef.current = 0;
      return undefined;
    }
    if (quotaPendingAttemptsRef.current >= MAX_PENDING_REREADS) return undefined;
    if (!isDocumentVisible()) return undefined;
    const timer = window.setTimeout(() => {
      if (!isDocumentVisible()) return;
      quotaPendingAttemptsRef.current += 1;
      void readQuota();
    }, PENDING_REREAD_MS);
    return () => window.clearTimeout(timer);
  }, [
    canReadModels,
    routeSurfaceActive,
    quotaPending,
    quotaState.settled,
    quotaState.refreshing,
    quotaState.settledCount,
    readQuota,
  ]);

  const balancePending =
    !balanceState.failed && (balanceState.data?.pending?.length ?? 0) > 0;
  const balancePendingAttemptsRef = useRef(0);
  useEffect(() => {
    if (!canReadModels || !routeSurfaceActive || !balanceState.settled || balanceState.refreshing) {
      return undefined;
    }
    if (!balancePending) {
      balancePendingAttemptsRef.current = 0;
      return undefined;
    }
    if (balancePendingAttemptsRef.current >= MAX_PENDING_REREADS) return undefined;
    if (!isDocumentVisible()) return undefined;
    const timer = window.setTimeout(() => {
      if (!isDocumentVisible()) return;
      balancePendingAttemptsRef.current += 1;
      void readBalance();
    }, PENDING_REREAD_MS);
    return () => window.clearTimeout(timer);
  }, [
    canReadModels,
    routeSurfaceActive,
    balancePending,
    balanceState.settled,
    balanceState.refreshing,
    balanceState.settledCount,
    readBalance,
  ]);

  // ── Coalesced live workbench events (at most 1 per 5s, none while hidden) ─

  useEffect(() => {
    if (!canReadRunning && !canReadTemplates) return undefined;

    const runningCoalescer = createEventCoalescer(() => {
      if (canReadRunning) void readRunning();
    }, EVENT_COALESCE_MS);
    const templatesCoalescer = createEventCoalescer(() => {
      if (canReadTemplates) void readTemplates();
    }, EVENT_COALESCE_MS);
    const modelBotsCoalescer = createEventCoalescer(() => {
      if (canReadModels) void readModelBots();
    }, EVENT_COALESCE_MS);

    const onVisibility = () => {
      if (!isDocumentVisible()) return;
      runningCoalescer.flushIfPending();
      templatesCoalescer.flushIfPending();
      modelBotsCoalescer.flushIfPending();
    };
    document.addEventListener('visibilitychange', onVisibility);

    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        if (canReadRunning) runningCoalescer.trigger();
        if (canReadTemplates) templatesCoalescer.trigger();
      },
      onRunsUpdated: () => {
        if (canReadRunning) runningCoalescer.trigger();
      },
      onTurnStart: () => {
        if (canReadRunning) runningCoalescer.trigger();
      },
      onTurnEnd: () => {
        if (canReadRunning) runningCoalescer.trigger();
      },
      onSessionStatus: () => {
        if (canReadRunning) runningCoalescer.trigger();
      },
      onBotsChanged: () => {
        if (canReadTemplates) templatesCoalescer.trigger();
        if (canReadModels) modelBotsCoalescer.trigger();
      },
      onAuthorizationChanged: () => {
        if (canReadTemplates) templatesCoalescer.trigger();
      },
    });

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibility);
      runningCoalescer.dispose();
      templatesCoalescer.dispose();
      modelBotsCoalescer.dispose();
    };
  }, [api, canReadModels, canReadRunning, canReadTemplates, readModelBots, readRunning, readTemplates]);

  // ── Derived view models ─────────────────────────────────────────────

  const sources = canReadModels ? sourcesState.data : null;
  const sourcesReady = canReadModels && sourcesState.everOk && !sourcesState.failed;
  const quotaSummary = canReadModels ? quotaState.data : null;
  const botStatuses = canReadModels ? modelBotsState.data : null;
  // Monotonic: a retry after a failure keeps `failed: true` until the new response succeeds,
  // so it never flips back to "all have a model" while a request hangs.
  const botStatusesReady = canReadModels && modelBotsState.everOk && !modelBotsState.failed;
  const balanceSummary = canReadModels ? balanceState.data : null;

  // Every partner runs on Vibey; its catalog names the models as the settings beside this do.
  const partnerModels = useMemo(
    () => bots.map((bot) => botStatuses?.find((status) => status.handle === bot.handle)?.model
      ?? agents.find((agent) => agent.name === bot.agent_name)?.model),
    [agents, bots, botStatuses],
  );
  const modelLabels = useRememberedModelLabels('vibey', partnerModels);

  const partners = useMemo(
    () =>
      derivePartnerRows({
        bots,
        botStatuses,
        agents: canReadTemplates ? agents : [],
        sources,
        balanceSummary,
        sourcesReady,
        displayName: botDisplayName,
        modelLabels,
        now,
      }),
    [bots, botStatuses, canReadTemplates, agents, sources, balanceSummary, sourcesReady, botDisplayName, modelLabels, now],
  );

  const quotaReadFailedAtMs =
    canReadModels && quotaState.everOk && quotaState.failed ? quotaState.fetchedAtMs : null;
  const rawQuotaRows = useMemo(
    () => (canReadModels ? deriveQuotaRows(quotaSummary, now, quotaReadFailedAtMs) : []),
    [canReadModels, quotaSummary, now, quotaReadFailedAtMs],
  );

  const balanceReadFailedAtMs =
    canReadModels && balanceState.everOk && balanceState.failed ? balanceState.fetchedAtMs : null;
  const rawBalanceRows = useMemo(
    () => (canReadModels ? deriveBalanceRows(balanceSummary, now, balanceReadFailedAtMs) : []),
    [canReadModels, balanceSummary, now, balanceReadFailedAtMs],
  );

  const handlePointerHoldChange = useCallback(
    (held: boolean) => {
      setPointerHeld(held);
      if (held) {
        setHeldQuotaOrder((prev) => prev ?? rawQuotaRows.map((row) => row.id));
        setHeldBalanceOrder((prev) => prev ?? rawBalanceRows.map((row) => row.id));
      } else {
        setHeldQuotaOrder(null);
        setHeldBalanceOrder(null);
      }
    },
    [rawQuotaRows, rawBalanceRows],
  );

  const quotaRows = useMemo(
    () => (pointerHeld ? keepRowOrder(rawQuotaRows, heldQuotaOrder) : rawQuotaRows),
    [pointerHeld, rawQuotaRows, heldQuotaOrder],
  );

  const balanceRows = useMemo(
    () => (pointerHeld ? keepRowOrder(rawBalanceRows, heldBalanceOrder) : rawBalanceRows),
    [pointerHeld, rawBalanceRows, heldBalanceOrder],
  );

  const quotaSectionStatus: IntelligenceSectionStatus = !canReadModels
    ? 'ready'
    : !quotaState.settled
      ? 'loading'
      : !quotaState.everOk && quotaState.failed
        ? 'unread'
        : 'ready';

  const balanceSectionStatus: IntelligenceSectionStatus = !canReadModels
    ? 'ready'
    : !balanceState.settled
      ? 'loading'
      : !balanceState.everOk && balanceState.failed
        ? 'unread'
        : 'ready';

  const gateway = useMemo(
    () => deriveGatewaySummary(canReadModels ? sources : null),
    [canReadModels, sources],
  );

  const subtitle = useMemo(
    () =>
      deriveIntelligenceSubtitle({
        canReadModels,
        botsListed,
        partners,
        botStatuses,
        botStatusesReady,
        sourcesReady,
        sourcesCount: sources?.length ?? 0,
        quotaRows: rawQuotaRows,
        balanceSummary,
        balanceReadFailed: canReadModels && balanceState.failed,
      }),
    [
      canReadModels,
      botsListed,
      partners,
      botStatuses,
      botStatusesReady,
      sourcesReady,
      sources,
      rawQuotaRows,
      balanceSummary,
      balanceState.failed,
    ],
  );

  const botAgentNames = useMemo(
    () => liveBotAgentNames({ bots, listed: botsListed, canManage: canManageBots }),
    [bots, botsListed, canManageBots],
  );
  const templateCount = useMemo(() => {
    if (!canReadTemplates || templatesUnread) return null;
    return agents.filter((agent) => (botAgentNames ? !botAgentNames.has(agent.name) : !agent.bot))
      .length;
  }, [agents, botAgentNames, canReadTemplates, templatesUnread]);

  // First-load skeleton waits for core reads AND up to 1.5s for quota & balance so fast
  // answers paint in place and slow reads switch to height-preserving placeholders.
  // Because `settled` is monotonic, retries NEVER fall back to the skeleton.
  const waitingOptional =
    canReadModels && !optionalWaitElapsed && (!quotaState.settled || !balanceState.settled);
  const initialLoading =
    !botsLoaded ||
    (canReadModels && (!sourcesState.settled || !modelBotsState.settled)) ||
    (canReadRunning && !runningLoaded) ||
    (canReadTemplates && !templatesLoaded) ||
    waitingOptional;

  // ── Navigation handlers ─────────────────────────────────────────────

  const handleAddPartner = useCallback(() => {
    openBotProfile({ kind: 'create' });
  }, [openBotProfile]);

  const handleSelectPartner = useCallback(
    (partner: IntelligencePartnerRow) => {
      if (onSelectPartner) {
        onSelectPartner(partner);
        return;
      }
      if (canManageBots) {
        navigate(`/agents?agent=${encodeURIComponent(partner.agentName)}`);
        return;
      }
      navigate(botSessionPath({ session_id: partner.sessionId }));
    },
    [canManageBots, navigate, onSelectPartner],
  );

  const handleOpenSettingsRoute = useCallback(
    (to: string) => {
      navigate(to, { state: settingsOverlayContinuationState(location) });
    },
    [location, navigate],
  );

  const handleOpenBalance = useCallback(
    (to: string) => {
      navigate(to);
    },
    [navigate],
  );

  const handleOpenGateway = useCallback(() => {
    navigate(MODEL_HUB_SETTINGS_PATH, { state: settingsOverlayContinuationState(location) });
  }, [location, navigate]);

  const handleOpenRunning = useCallback(() => {
    navigate('/agents?tab=running');
  }, [navigate]);

  const handleOpenTemplates = useCallback(() => {
    navigate('/agents?tab=definitions');
  }, [navigate]);

  return (
    <>
      <IntelligencePageView
        wide={wide}
        loading={initialLoading}
        topSlot={topSlot}
        subtitle={subtitle}
        partners={partners}
        quota={quotaRows}
        quotaStatus={quotaSectionStatus}
        balance={balanceRows}
        balanceStatus={balanceSectionStatus}
        gateway={gateway}
        running={canReadRunning ? runningCount : null}
        templates={templateCount}
        now={now}
        canManageBots={canManageBots}
        canReadModels={canReadModels}
        canReadRunning={canReadRunning}
        canReadTemplates={canReadTemplates}
        selectedHandle={selectedHandle}
        detail={detail}
        onAddPartner={handleAddPartner}
        onGlobalPrompts={capabilities.can_manage_agents ? () => setShowGlobalPrompts(true) : undefined}
        onSelectPartner={handleSelectPartner}
        onOpenQuota={handleOpenSettingsRoute}
        onOpenBalance={handleOpenBalance}
        onOpenGateway={handleOpenGateway}
        onOpenRunning={handleOpenRunning}
        onOpenTemplates={handleOpenTemplates}
        onPointerHoldChange={handlePointerHoldChange}
      />
      {showGlobalPrompts ? (
        <LazyGlobalPromptsDialog open onClose={() => setShowGlobalPrompts(false)} />
      ) : null}
    </>
  );
}
