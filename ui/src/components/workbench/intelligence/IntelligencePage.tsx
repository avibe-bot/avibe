// Container for 智能 (Intelligence): owns all reads, capability gates,
// visibility-scoped polling, 5-second event coalescing, order holding, and navigation.
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';

import { MODEL_HUB_SETTINGS_PATH } from '@/components/settings/models/modelHubRoutes';
import { ApiCallError, modelsApi } from '@/components/settings/models/modelsApi';
import {
  beginRegionRead,
  failRegionRead,
  foldRegionRead,
  loadingRegion,
  readyRegion,
  unreadRegion,
  type RegionRead,
} from '@/components/settings/models/regionRead';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import { useApi } from '@/context/ApiContext';
import { useBotOrderHold, useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { ModelBotStatus, VibeAgentBrief } from '@/lib/apiClient/types';
import { botSessionPath, liveBotAgentNames } from '@/lib/bots';
import { onPageReactivated } from '@/lib/pageActivity';
import { isSettingsRoutePath, settingsOverlayContinuationState } from '@/lib/settingsOverlay';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useVisibleNow } from '@/lib/useVisibleNow';

import {
  deriveBalanceRows,
  deriveGatewaySummary,
  deriveIntelligenceSubtitle,
  derivePartnerRows,
  deriveQuotaRows,
  type IntelligencePartnerRow,
} from './intelligenceState';
import { IntelligencePageView } from './IntelligencePageView';

const VISIBLE_POLL_MS = 60_000;
const QUOTA_POLL_MS = 5 * 60_000;
const EVENT_COALESCE_MS = 5_000;
const PENDING_REREAD_MS = 2_000;
const MAX_PENDING_REREADS = 6;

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
        if (!pending) return;
        if (!isDocumentVisible()) return;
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

  const [pointerHeld, setPointerHeld] = useState(false);
  const [heldQuotaOrder, setHeldQuotaOrder] = useState<string[] | null>(null);
  const [heldBalanceOrder, setHeldBalanceOrder] = useState<string[] | null>(null);
  useBotOrderHold(pointerHeld);

  // ── Region reads ────────────────────────────────────────────────────

  const [sourcesRead, setSourcesRead] = useState<RegionRead<Source[]>>(() =>
    canReadModels ? loadingRegion() : unreadRegion(false),
  );
  const [quotaRead, setQuotaRead] = useState<RegionRead<QuotaSummary>>(() =>
    canReadModels ? loadingRegion() : unreadRegion(false),
  );
  const [modelBotsRead, setModelBotsRead] = useState<RegionRead<ModelBotStatus[]>>(() =>
    canReadModels ? loadingRegion() : unreadRegion(false),
  );
  const [balanceRead, setBalanceRead] = useState<RegionRead<BalanceSummary | null>>(() =>
    canReadModels ? loadingRegion() : unreadRegion(false),
  );
  const [runningCount, setRunningCount] = useState<number | null>(null);
  const [runningLoaded, setRunningLoaded] = useState(!canReadRunning);
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [templatesLoaded, setTemplatesLoaded] = useState(!canReadTemplates);
  const [templatesUnread, setTemplatesUnread] = useState(false);
  const templatesLoadedRef = useRef(!canReadTemplates);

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
    setSourcesRead(beginRegionRead);
    try {
      const list = await modelsApi.listSources();
      if (!aliveRef.current || seq !== sourcesSeqRef.current) return;
      setSourcesRead(readyRegion(list));
    } catch {
      if (!aliveRef.current || seq !== sourcesSeqRef.current) return;
      setSourcesRead((prev) => failRegionRead(prev));
    }
  }, [canReadModels]);

  const readQuota = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++quotaSeqRef.current;
    setQuotaRead(beginRegionRead);
    try {
      const summary = await modelsApi.getQuota();
      if (!aliveRef.current || seq !== quotaSeqRef.current) return;
      setQuotaRead(readyRegion(summary));
    } catch {
      if (!aliveRef.current || seq !== quotaSeqRef.current) return;
      setQuotaRead((prev) => failRegionRead(prev));
    }
  }, [canReadModels]);

  const readModelBots = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++modelBotsSeqRef.current;
    setModelBotsRead(beginRegionRead);
    try {
      const result = await api.getModelBots();
      if (!aliveRef.current || seq !== modelBotsSeqRef.current) return;
      if (!result.available) {
        // 404: endpoint not on server yet -> status is unknown, never "all well".
        setModelBotsRead(unreadRegion(false));
        return;
      }
      setModelBotsRead(readyRegion(result.bots));
    } catch {
      if (!aliveRef.current || seq !== modelBotsSeqRef.current) return;
      setModelBotsRead((prev) => failRegionRead(prev));
    }
  }, [api, canReadModels]);

  const readBalance = useCallback(async () => {
    if (!canReadModels) return;
    const seq = ++balanceSeqRef.current;
    setBalanceRead(beginRegionRead);
    try {
      const summary = await modelsApi.getBalance();
      if (!aliveRef.current || seq !== balanceSeqRef.current) return;
      setBalanceRead(readyRegion(summary));
    } catch (error) {
      if (!aliveRef.current || seq !== balanceSeqRef.current) return;
      if (error instanceof ApiCallError && error.responseStatus === 404) {
        // 404: balance endpoint absent on older server -> omit balance section cleanly.
        setBalanceRead(readyRegion(null));
        return;
      }
      setBalanceRead((prev) => failRegionRead(prev));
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
      // Keep last known agents on transient failure; only mark unread if never read.
      if (!templatesLoadedRef.current) {
        setTemplatesUnread(true);
      }
      templatesLoadedRef.current = true;
      setTemplatesLoaded(true);
    }
  }, [api, canReadTemplates]);

  // After a relay top-up, `/api/models/bots` can keep reporting balance exhausted
  // until balance is read again; read balance first, then bots.
  const readBalanceThenBots = useCallback(async () => {
    if (!canReadModels) return;
    await readBalance();
    if (!aliveRef.current) return;
    await readModelBots();
  }, [canReadModels, readBalance, readModelBots]);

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

  // When returning from Settings (e.g. after 「重新查询」 on a topped-up relay),
  // read balance first and then re-read `/api/models/bots` so partners clear promptly.
  const prevPathnameRef = useRef(location.pathname);
  useEffect(() => {
    const prev = prevPathnameRef.current;
    prevPathnameRef.current = location.pathname;
    if (!canReadModels) return;
    if (isSettingsRoutePath(prev) && !isSettingsRoutePath(location.pathname)) {
      void readSources();
      void readQuota();
      void readBalanceThenBots();
    }
  }, [canReadModels, location.pathname, readBalanceThenBots, readQuota, readSources]);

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

  // ── Visible-only polling (60s bots/balance/running, 5m quota) & reactivation ─

  useEffect(() => {
    if (!canReadModels && !canReadRunning && !canReadTemplates) return undefined;

    let pollTimer: number | undefined;
    let quotaTimer: number | undefined;

    const armPoll = () => {
      window.clearTimeout(pollTimer);
      if (!isDocumentVisible()) return;
      pollTimer = window.setTimeout(() => {
        if (!isDocumentVisible()) return;
        if (canReadModels) void readBalanceThenBots();
        if (canReadRunning) void readRunning();
        armPoll();
      }, VISIBLE_POLL_MS);
    };

    const armQuota = () => {
      window.clearTimeout(quotaTimer);
      if (!canReadModels || !isDocumentVisible()) return;
      quotaTimer = window.setTimeout(() => {
        if (!isDocumentVisible()) return;
        void readQuota();
        armQuota();
      }, QUOTA_POLL_MS);
    };

    armPoll();
    armQuota();

    const onVisibility = () => {
      if (isDocumentVisible()) {
        armPoll();
        armQuota();
      } else {
        window.clearTimeout(pollTimer);
        window.clearTimeout(quotaTimer);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);

    const stopReactivation = onPageReactivated(() => {
      if (canReadModels) {
        void readSources();
        void readQuota();
        void readBalanceThenBots();
      }
      if (canReadRunning) void readRunning();
      if (canReadTemplates) void readTemplates();
      armPoll();
      armQuota();
    });

    return () => {
      window.clearTimeout(pollTimer);
      window.clearTimeout(quotaTimer);
      document.removeEventListener('visibilitychange', onVisibility);
      stopReactivation();
    };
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

  // ── Short pending rereads for quota & balance while visible ─────────

  const quotaPendingKey = foldRegionRead<QuotaSummary, string | null>(quotaRead, {
    loading: () => null,
    ready: (data) => (data.pending ?? []).join('\u0000'),
    unread: () => null,
    degraded: () => null,
  });
  const quotaPendingAttemptsRef = useRef(0);
  useEffect(() => {
    if (!canReadModels || quotaPendingKey === null) return undefined;
    if (quotaPendingKey === '') {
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
  }, [canReadModels, quotaPendingKey, quotaRead, readQuota]);

  const balancePendingKey = foldRegionRead<BalanceSummary | null, string | null>(balanceRead, {
    loading: () => null,
    ready: (data) => (data?.pending ?? []).join('\u0000'),
    unread: () => null,
    degraded: () => null,
  });
  const balancePendingAttemptsRef = useRef(0);
  useEffect(() => {
    if (!canReadModels || balancePendingKey === null) return undefined;
    if (balancePendingKey === '') {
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
  }, [canReadModels, balancePendingKey, balanceRead, readBalance]);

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

  const sources = foldRegionRead<Source[], Source[] | null>(sourcesRead, {
    loading: () => null,
    ready: (data) => data,
    unread: () => null,
    degraded: (staleData) => staleData,
  });
  const sourcesReady = sourcesRead.kind === 'ready' || sourcesRead.kind === 'degraded';

  const quotaSummary = foldRegionRead<QuotaSummary, QuotaSummary | null>(quotaRead, {
    loading: () => null,
    ready: (data) => data,
    unread: () => null,
    degraded: (staleData) => staleData,
  });

  const botStatuses = foldRegionRead<ModelBotStatus[], ModelBotStatus[] | null>(modelBotsRead, {
    loading: () => null,
    ready: (data) => data,
    unread: () => null,
    degraded: (staleData) => staleData,
  });
  const botStatusesReady =
    modelBotsRead.kind === 'ready' ||
    (modelBotsRead.kind === 'degraded' && modelBotsRead.cause === 'refreshing');

  const balanceSummary = foldRegionRead<BalanceSummary | null, BalanceSummary | null>(balanceRead, {
    loading: () => null,
    ready: (data) => data,
    unread: () => null,
    degraded: (staleData) => staleData,
  });

  const partners = useMemo(
    () =>
      derivePartnerRows({
        bots,
        botStatuses: canReadModels ? botStatuses : null,
        agents: canReadTemplates ? agents : [],
        sources: canReadModels ? sources : null,
        displayName: botDisplayName,
        now,
      }),
    [bots, canReadModels, botStatuses, canReadTemplates, agents, sources, botDisplayName, now],
  );

  const rawQuotaRows = useMemo(
    () => (canReadModels ? deriveQuotaRows(quotaSummary, now) : []),
    [canReadModels, quotaSummary, now],
  );
  const rawBalanceRows = useMemo(
    () => (canReadModels ? deriveBalanceRows(balanceSummary, now) : []),
    [canReadModels, balanceSummary, now],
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

  const gateway = useMemo(
    () => deriveGatewaySummary(canReadModels ? sources : null),
    [canReadModels, sources],
  );

  const subtitle = useMemo(
    () =>
      deriveIntelligenceSubtitle({
        canReadModels,
        partners,
        botStatuses: canReadModels ? botStatuses : null,
        botStatusesReady: canReadModels && botStatusesReady,
        sourcesReady: canReadModels && sourcesReady,
        sourcesCount: sources?.length ?? 0,
        quotaRows: rawQuotaRows,
        balanceSummary: canReadModels ? balanceSummary : null,
      }),
    [
      canReadModels,
      partners,
      botStatuses,
      botStatusesReady,
      sourcesReady,
      sources,
      rawQuotaRows,
      balanceSummary,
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

  // First load shows skeleton until core reads settle (never a wrong "0" or "没有").
  const initialLoading =
    !botsLoaded ||
    (canReadModels && (sourcesRead.kind === 'loading' || modelBotsRead.kind === 'loading')) ||
    (canReadRunning && !runningLoaded) ||
    (canReadTemplates && !templatesLoaded);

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
    <IntelligencePageView
      wide={wide}
      loading={initialLoading}
      topSlot={topSlot}
      subtitle={subtitle}
      partners={partners}
      quota={quotaRows}
      balance={balanceRows}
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
      onSelectPartner={handleSelectPartner}
      onOpenQuota={handleOpenSettingsRoute}
      onOpenBalance={handleOpenSettingsRoute}
      onOpenGateway={handleOpenGateway}
      onOpenRunning={handleOpenRunning}
      onOpenTemplates={handleOpenTemplates}
      onPointerHoldChange={handlePointerHoldChange}
    />
  );
}
