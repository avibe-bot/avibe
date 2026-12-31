import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { ApiError, useApi } from './ApiContext';
import {
  BotsContext,
  BotsStoreContext,
  createBotsTrackedStore,
  type BotProfileRequest,
  type BotRuntimeStatus,
  type BotsState,
} from './BotsContext';
import { UNKNOWN_BOT_ROSTER, useBotRoster } from './BotRosterContext';
import { useInstanceAuthorization } from './InstanceAuthorizationContext';
import {
  MAIN_BOT_SESSION_ID,
  botDisplayName,
  botLimitReached,
  keepBotOrder,
  nextBotActivityReadOrder,
  notePartnerSessions,
  parseBot,
  parseBotLimit,
  parseMainBotUnavailable,
  type Bot,
  type BotLimit,
  type MainBotUnavailableCode,
} from '../lib/bots';
import {
  deleteLocalSnapshot,
  getLocalSnapshotEpoch,
  getLocalSnapshotPrincipal,
  readLocalSnapshot,
  subscribeLocalSnapshotPrincipal,
  writeLocalSnapshot,
} from '../lib/localSnapshots';
import { setVoiceVocabulary } from '../lib/voiceVocabulary';

const EMPTY_STATUS_BY_SESSION: Record<string, BotRuntimeStatus> = {};
const BOTS_SNAPSHOT_KEY = 'bots:roster';
const BOTS_SNAPSHOT_SCHEMA = 1;

type BotsSnapshot = {
  bots: Bot[];
  limit: BotLimit | null;
  mainBotUnavailable: MainBotUnavailableCode | null;
};

/** Drop transient runtime status before caching so an offline partner never
 *  renders a stale pulsing running dot. */
function stripTransientBotState(bot: Bot): Bot {
  if (!('agent_status' in bot)) return bot;
  const { agent_status: _status, ...rest } = bot;
  return rest;
}

function parseBotsSnapshot(value: unknown): BotsSnapshot | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const raw = value as Record<string, unknown>;
  if (!Array.isArray(raw.bots)) return null;
  const bots: Bot[] = [];
  for (const item of raw.bots) {
    const parsed = parseBot(item);
    if (!parsed) return null;
    bots.push(stripTransientBotState(parsed));
  }
  const limit = raw.limit == null ? null : parseBotLimit(raw.limit);
  if (raw.limit != null && limit === null) return null;
  const mainBotUnavailable = raw.mainBotUnavailable == null ? null : parseMainBotUnavailable(raw.mainBotUnavailable);
  if (raw.mainBotUnavailable != null && mainBotUnavailable === null) return null;
  return { bots, limit, mainBotUnavailable };
}

/** Owns the readable Bot roster (`GET /api/bots`) and each Bot Session's running state
 *  for everyone who can read the instance, plus owner-only management state (limit,
 *  profile dialog, hide-details toggle, write refresh) kept strictly behind `canManage`.
 *
 *  The list is in the server's order (docs/plans/bots.md D13): the main Bot first,
 *  then by recent use, updated through `bots.changed`. A list under the user's hand
 *  holds its order (`holdOrder`) and moves once released.
 *
 *  Non-owners receive a smaller roster payload (handle, display_name, avatar,
 *  session_id, builtin — no limit, role, agent_name, or hide_details) and never
 *  call owner-only management routes. */
function useReadableBotRoster(canRead: boolean, canManage: boolean) {
  const api = useApi();
  const [rawBots, setBots] = useState<Bot[]>([]);
  const [ownerLimit, setLimit] = useState<BotLimit | null>(null);
  const [mainBotUnavailable, setMainBotUnavailable] = useState<MainBotUnavailableCode | null>(null);
  const [loaded, setLoaded] = useState(false);
  // A list the server returned, as opposed to a first read that merely ended.
  const [listed, setListed] = useState(false);
  // Rows painted from the device's per-reader snapshot before a live answer lands.
  // Never flips `listed` or `BotRosterContext.known`, so OS app-icon badges still
  // wait for an authoritative server answer.
  const [painted, setPainted] = useState(false);
  const [rosterReadOrder, setRosterReadOrder] = useState(0);
  // A non-owner read explicitly refused (403 on an older server before non-owner Bots):
  // degrade cleanly to no-Bots so the phone tab bar keeps `+` and Inbox badges still sync.
  const [denied, setDenied] = useState(false);
  const [statuses, setStatusBySession] = useState<Record<string, BotRuntimeStatus>>({});
  // The order a held list keeps (handles), while any hold is open.
  const [heldOrder, setHeldOrder] = useState<string[] | null>(null);
  const holdsRef = useRef(0);
  // The list's own order, as the last read returned it.
  const orderRef = useRef<string[]>([]);
  const readRef = useRef(0);
  const refreshScheduledRef = useRef(false);
  const inFlightPrincipalRef = useRef<string | null | undefined>(undefined);
  const pendingStatusReconcileRef = useRef(false);
  const sessionIdsRef = useRef<Set<string>>(new Set());
  const streamLiveRef = useRef(false);
  // Snapshot fencing: prevents late snapshot reads from painting over a live
  // answer, a 401/403 refusal, an authorization change, or another reader.
  const liveCommittedRef = useRef(false);
  const refusedRef = useRef(false);
  const snapshotEpochRef = useRef(0);
  const seededPrincipalRef = useRef<string | null>(null);
  const authoritativePrincipalRef = useRef<string | null>(null);
  const canReadRef = useRef(canRead);
  const canManageRef = useRef(canManage);
  useLayoutEffect(() => {
    canReadRef.current = canRead;
    canManageRef.current = canManage;
  }, [canRead, canManage]);

  const clearRosterState = useCallback(() => {
    notePartnerSessions([]);
    setBots([]);
    orderRef.current = [];
    sessionIdsRef.current = new Set();
    setLimit(null);
    setMainBotUnavailable(null);
    setStatusBySession({});
    setLoaded(false);
    setListed(false);
    setPainted(false);
    liveCommittedRef.current = false;
    seededPrincipalRef.current = null;
    authoritativePrincipalRef.current = null;
  }, []);

  const readStatuses = useCallback(
    async (sessionIds: string[]) => {
      await Promise.all(
        sessionIds.map(async (sessionId) => {
          try {
            const session = await api.getSession(sessionId, { cache: false, handleError: false });
            const status = session?.agent_status;
            if (status === 'idle' || status === 'running' || status === 'failed') {
              setStatusBySession((prev) => (prev[sessionId] === status ? prev : { ...prev, [sessionId]: status }));
            }
          } catch {
            // A Bot's dot is decoration; an unreadable Session just shows none.
          }
        }),
      );
    },
    [api],
  );

  const refresh = useCallback(async (options?: { refreshStatuses?: boolean }) => {
    refreshScheduledRef.current = false;
    if (!canRead) return;
    if (options?.refreshStatuses) pendingStatusReconcileRef.current = true;
    const read = ++readRef.current;
    const readOrder = nextBotActivityReadOrder();
    const principalAtStart = getLocalSnapshotPrincipal();
    inFlightPrincipalRef.current = principalAtStart;
    const snapshotEpochAtStart = getLocalSnapshotEpoch();
    try {
      const { bots: next, limit, main_bot_unavailable: unavailable } = await api.listBots({ cache: false });
      if (read !== readRef.current) return;
      const refreshStatuses = pendingStatusReconcileRef.current;
      pendingStatusReconcileRef.current = false;
      const nextUnavailable = canManage ? (unavailable ?? null) : null;
      const nextLimit = canManage ? limit : null;
      refusedRef.current = false;
      liveCommittedRef.current = true;
      seededPrincipalRef.current = null;
      const currentPrincipal = getLocalSnapshotPrincipal();
      if (principalAtStart && principalAtStart === currentPrincipal) {
        authoritativePrincipalRef.current = principalAtStart;
      } else if (!principalAtStart && currentPrincipal) {
        authoritativePrincipalRef.current = currentPrincipal;
      }
      notePartnerSessions(next);
      setBots(next);
      orderRef.current = next.map((bot) => bot.handle);
      setLimit(nextLimit);
      setMainBotUnavailable(nextUnavailable);
      setDenied(false);
      setPainted(false);
      setListed(true);
      setRosterReadOrder(readOrder);
      if (
        principalAtStart
        && principalAtStart === currentPrincipal
        && snapshotEpochAtStart === getLocalSnapshotEpoch()
      ) {
        void writeLocalSnapshot(BOTS_SNAPSHOT_KEY, BOTS_SNAPSHOT_SCHEMA, {
          bots: next.map(stripTransientBotState),
          limit: nextLimit,
          mainBotUnavailable: nextUnavailable,
        } satisfies BotsSnapshot);
      }
      const known = sessionIdsRef.current;
      const seeded: Record<string, BotRuntimeStatus> = {};
      const needsFetch: string[] = [];
      for (const bot of next) {
        if (bot.builtin && nextUnavailable !== null) continue;
        const isFresh = !known.has(bot.session_id);
        if (bot.agent_status) {
          if (isFresh || refreshStatuses) seeded[bot.session_id] = bot.agent_status;
        } else if (isFresh || refreshStatuses) {
          needsFetch.push(bot.session_id);
        }
      }
      if (Object.keys(seeded).length > 0 || nextUnavailable !== null) {
        setStatusBySession((prev) => {
          let changed = false;
          const merged = { ...prev };
          if (nextUnavailable !== null && MAIN_BOT_SESSION_ID in merged) {
            delete merged[MAIN_BOT_SESSION_ID];
            changed = true;
          }
          for (const [id, status] of Object.entries(seeded)) {
            if (merged[id] !== status) {
              merged[id] = status;
              changed = true;
            }
          }
          return changed ? merged : prev;
        });
      }
      sessionIdsRef.current = new Set(
        next.filter((bot) => !(bot.builtin && nextUnavailable !== null)).map((bot) => bot.session_id),
      );
      if (needsFetch.length > 0) void readStatuses(needsFetch);
    } catch (err) {
      if (read !== readRef.current) return;
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        refusedRef.current = true;
        pendingStatusReconcileRef.current = false;
        clearRosterState();
        if (principalAtStart && principalAtStart === getLocalSnapshotPrincipal()) {
          void deleteLocalSnapshot(BOTS_SNAPSHOT_KEY);
        }
        if (!canManage && err.status === 403) setDenied(true);
      }
      // Keep the last list (live or painted) on transient errors: a failed refetch is not "no Bots".
    } finally {
      if (read === readRef.current) {
        inFlightPrincipalRef.current = undefined;
        setLoaded(true);
      }
    }
  }, [api, canRead, canManage, clearRosterState, readStatuses]);

  // Paint the reader's last confirmed partner strip on cold start / offline before
  // `GET /api/bots` answers, and clear immediately if the reader changes.
  useEffect(() => {
    let cancelled = false;
    let lastPrincipal: string | null = getLocalSnapshotPrincipal();
    let needsRefreshOnNextReader = false;

    const seed = async (principal: string | null) => {
      if (!principal || !canReadRef.current || liveCommittedRef.current || refusedRef.current) return;
      const epoch = snapshotEpochRef.current;
      const snapshot = await readLocalSnapshot(BOTS_SNAPSHOT_KEY, BOTS_SNAPSHOT_SCHEMA, parseBotsSnapshot);
      if (
        cancelled
        || !snapshot
        || !canReadRef.current
        || liveCommittedRef.current
        || refusedRef.current
        || snapshotEpochRef.current !== epoch
        || getLocalSnapshotPrincipal() !== principal
      ) {
        return;
      }
      seededPrincipalRef.current = principal;
      notePartnerSessions(snapshot.bots);
      setBots(snapshot.bots);
      orderRef.current = snapshot.bots.map((bot) => bot.handle);
      setLimit(canManageRef.current ? snapshot.limit : null);
      setMainBotUnavailable(canManageRef.current ? snapshot.mainBotUnavailable : null);
      setPainted(true);
    };

    void seed(lastPrincipal);
    const unsubscribe = subscribeLocalSnapshotPrincipal((principal) => {
      if (principal === lastPrincipal) return;
      lastPrincipal = principal;
      refusedRef.current = false;
      if (principal === null) {
        readRef.current += 1;
        inFlightPrincipalRef.current = undefined;
        snapshotEpochRef.current += 1;
        needsRefreshOnNextReader = true;
        clearRosterState();
        setDenied(false);
        return;
      }
      const hadOtherReaderData =
        (seededPrincipalRef.current !== null && seededPrincipalRef.current !== principal)
        || (authoritativePrincipalRef.current !== null && authoritativePrincipalRef.current !== principal);
      const anonymousReadInFlight = inFlightPrincipalRef.current === null;
      if (hadOtherReaderData || anonymousReadInFlight) {
        readRef.current += 1;
        inFlightPrincipalRef.current = undefined;
        snapshotEpochRef.current += 1;
        if (hadOtherReaderData) {
          clearRosterState();
          setDenied(false);
        }
      }
      const shouldRefresh = needsRefreshOnNextReader || hadOtherReaderData || anonymousReadInFlight;
      needsRefreshOnNextReader = false;
      if (canReadRef.current) {
        void seed(principal);
        if (shouldRefresh && !refreshScheduledRef.current) {
          void refresh();
        }
      }
    });
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [clearRosterState, refresh]);

  useEffect(() => {
    if (!canRead) {
      // A reader who cannot read the instance gets nothing (the value below withholds
      // it), and a read still in flight for an earlier session is dropped.
      readRef.current += 1;
      inFlightPrincipalRef.current = undefined;
      refreshScheduledRef.current = false;
      snapshotEpochRef.current += 1;
      pendingStatusReconcileRef.current = false;
      notePartnerSessions([]);
      orderRef.current = [];
      sessionIdsRef.current = new Set();
      liveCommittedRef.current = false;
      seededPrincipalRef.current = null;
      authoritativePrincipalRef.current = null;
      queueMicrotask(() => {
        if (!canReadRef.current) clearRosterState();
      });
      return;
    }
    // Reset any prior server refusal when authorization changes, then read.
    refreshScheduledRef.current = true;
    queueMicrotask(() => {
      refusedRef.current = false;
      setDenied(false);
      void refresh();
    });
    const disconnect = api.connectWorkbenchEvents({
      onConnectionState: (state) => {
        streamLiveRef.current = state === 'connected';
      },
      onConnected: () => {
        // Nothing replays the gap: re-read the list, and fetch statuses only for rows
        // whose roster payload omitted `agent_status` (the Owner's shape).
        void refresh({ refreshStatuses: true });
      },
      onAuthorizationChanged: () => {
        readRef.current += 1;
        snapshotEpochRef.current += 1;
        refusedRef.current = false;
        clearRosterState();
        setDenied(false);
        void refresh();
      },
      onBotsChanged: () => {
        void refresh();
      },
      onSessionStatus: ({ session_id: sessionId, agent_status: status }) => {
        if (!sessionIdsRef.current.has(sessionId)) return;
        setStatusBySession((prev) => (prev[sessionId] === status ? prev : { ...prev, [sessionId]: status }));
      },
      onTurnStart: ({ session_id: sessionId }) => {
        if (!sessionIdsRef.current.has(sessionId)) return;
        setStatusBySession((prev) => (prev[sessionId] === 'running' ? prev : { ...prev, [sessionId]: 'running' }));
      },
    });
    return () => {
      streamLiveRef.current = false;
      disconnect();
    };
  }, [api, canRead, clearRosterState, refresh, readStatuses]);

  const holdOrder = useCallback(() => {
    // The first hold keeps the order shown now, which is the list's own: none was held.
    if (holdsRef.current === 0) setHeldOrder(orderRef.current);
    holdsRef.current += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      holdsRef.current -= 1;
      if (holdsRef.current === 0) setHeldOrder(null);
    };
  }, []);

  return {
    rawBots,
    setBots,
    ownerLimit,
    mainBotUnavailable,
    loaded,
    listed,
    painted,
    rosterReadOrder,
    denied,
    statuses,
    heldOrder,
    streamLiveRef,
    refresh,
    holdOrder,
  };
}

function useBotManagement({
  canManage,
  rawBots,
  setBots,
  streamLiveRef,
  refresh,
}: {
  canManage: boolean;
  rawBots: Bot[];
  setBots: React.Dispatch<React.SetStateAction<Bot[]>>;
  streamLiveRef: React.RefObject<boolean>;
  refresh: () => Promise<unknown>;
}) {
  const api = useApi();
  const [profileRequest, setProfileRequest] = useState<BotProfileRequest | null>(null);

  const afterWrite = useCallback(async () => {
    if (!canManage) return;
    if (!streamLiveRef.current) await refresh();
  }, [canManage, streamLiveRef, refresh]);

  const setHideDetails = useCallback(
    async (handle: string, hideDetails: boolean) => {
      if (!canManage) return false;
      const flip = (value: boolean) => (bots: Bot[]) =>
        bots.map((bot) => (bot.handle === handle ? { ...bot, hide_details: value } : bot));
      if (!rawBots.some((bot) => bot.handle === handle)) return false;
      setBots(flip(hideDetails));
      try {
        await api.updateBot(handle, { hide_details: hideDetails });
        return true;
      } catch {
        setBots(flip(!hideDetails));
        return false;
      } finally {
        void afterWrite();
      }
    },
    [api, canManage, rawBots, setBots, afterWrite],
  );

  const promoteChat = useCallback(
    async (sessionId: string, displayName: string): Promise<Bot> => {
      const bot = await api.promoteChatToBot({ session_id: sessionId, display_name: displayName });
      setBots((prev) => {
        const next = prev.some((each) => each.handle === bot.handle || each.session_id === bot.session_id)
          ? prev.map((each) => (each.handle === bot.handle || each.session_id === bot.session_id ? bot : each))
          : [...prev, bot];
        notePartnerSessions(next);
        return next;
      });
      await afterWrite();
      return bot;
    },
    [api, setBots, afterWrite],
  );

  const openProfile = useCallback(
    (request: BotProfileRequest) => {
      if (canManage) setProfileRequest(request);
    },
    [canManage],
  );

  const closeProfile = useCallback(() => setProfileRequest(null), []);

  return {
    afterWrite,
    setHideDetails,
    promoteChat,
    openProfile,
    profileRequest: canManage ? profileRequest : null,
    closeProfile,
  };
}

export const BotsProvider = ({ children }: { children: ReactNode }) => {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const canManage = capabilities.can_manage_instance === true;
  const canRead = capabilities.can_read_instance === true || canManage;
  const canChat = capabilities.can_chat === true || canManage;
  const roster = useReadableBotRoster(canRead, canManage);
  const management = useBotManagement({
    canManage,
    rawBots: roster.rawBots,
    setBots: roster.setBots,
    streamLiveRef: roster.streamLiveRef,
    refresh: roster.refresh,
  });

  const mainDefault = t('bots.mainDefaultName');
  // Who manages them sees Bots from first paint; a viewer waits for GET /api/bots (or a
  // confirmed per-reader snapshot from an earlier visit) to confirm this server serves them
  // (so a 403 on an older server degrades cleanly).
  const enabled = canManage || (canRead && (roster.listed || roster.painted) && !roster.denied);
  const rosterValue = useMemo<Omit<BotsState, 'statusBySession'>>(() => {
    const bots = !enabled ? [] : roster.heldOrder ? keepBotOrder(roster.rawBots, roster.heldOrder) : roster.rawBots;
    const limit = canManage ? roster.ownerLimit : null;
    const bySession = new Map(bots.map((bot) => [bot.session_id, bot]));
    const byAgent = new Map(
      canManage
        ? bots.filter((bot) => Boolean(bot.agent_name)).map((bot) => [bot.agent_name, bot] as const)
        : [],
    );
    const byHandle = new Map(bots.map((bot) => [bot.handle, bot]));
    return {
      enabled,
      canManage,
      bots,
      loaded: canRead && roster.loaded,
      listed: enabled && roster.listed,
      rosterReadOrder: enabled ? roster.rosterReadOrder : 0,
      mainBot: bots.find((bot) => bot.builtin) ?? null,
      mainBotUnavailable: enabled && canManage ? roster.mainBotUnavailable : null,
      limit,
      atLimit: canManage ? botLimitReached(limit) : false,
      botForSession: (sessionId) => (sessionId ? bySession.get(sessionId) : undefined),
      botForAgent: (agentName) => (agentName ? byAgent.get(agentName) : undefined),
      botForHandle: (handle) => (handle ? byHandle.get(handle) : undefined),
      displayName: (bot) => botDisplayName(bot, mainDefault),
      afterWrite: management.afterWrite,
      refresh: roster.refresh,
      holdOrder: roster.holdOrder,
      setHideDetails: management.setHideDetails,
      promoteChat: management.promoteChat,
      openProfile: management.openProfile,
      profileRequest: management.profileRequest,
      closeProfile: management.closeProfile,
    };
  }, [
    enabled,
    canRead,
    canManage,
    roster.rawBots,
    roster.heldOrder,
    roster.ownerLimit,
    roster.mainBotUnavailable,
    roster.loaded,
    roster.listed,
    roster.rosterReadOrder,
    roster.holdOrder,
    mainDefault,
    management.afterWrite,
    roster.refresh,
    management.setHideDetails,
    management.promoteChat,
    management.openProfile,
    management.profileRequest,
    management.closeProfile,
  ]);

  const statusBySession = useMemo(
    () => (enabled ? roster.statuses : EMPTY_STATUS_BY_SESSION),
    [enabled, roster.statuses],
  );

  const value = useMemo<BotsState>(
    () => ({
      ...rosterValue,
      statusBySession,
    }),
    [rosterValue, statusBySession],
  );

  const [store] = useState(() => createBotsTrackedStore(value));
  useLayoutEffect(() => {
    store.update(value);
  }, [store, value]);

  // The Inbox above the router splits its counts by this list (BotRosterContext).
  // A reader who cannot read the instance, or whose non-owner roster request was
  // refused (403 on an older server), has no Bots to wait for; otherwise the roster
  // is known once the server has returned it, since a transient read error is not "no Bots".
  const { publish } = useBotRoster();
  const rosterKnown = !canRead || roster.listed || (!canManage && roster.denied);
  useEffect(() => {
    publish({ known: rosterKnown, sessionIds: new Set(rosterValue.bots.map((bot) => bot.session_id)) });
  }, [publish, rosterKnown, rosterValue.bots]);
  // Signing out unmounts this provider; the next reader's list is not known yet.
  useEffect(() => () => publish(UNKNOWN_BOT_ROSTER), [publish]);

  // Dictation hears the Bots by the names the reader sees, the main Bot's first,
  // only for readers who can chat; a rename lands here with the list.
  useEffect(() => {
    if (!canChat) {
      setVoiceVocabulary([]);
      return;
    }
    const names = [...rosterValue.bots]
      .filter((bot) => !(bot.builtin && rosterValue.mainBotUnavailable))
      .sort((a, b) => Number(b.builtin) - Number(a.builtin))
      .map(rosterValue.displayName);
    setVoiceVocabulary(names);
  }, [canChat, rosterValue.bots, rosterValue.mainBotUnavailable, rosterValue.displayName]);
  useEffect(() => () => setVoiceVocabulary([]), []);

  return (
    <BotsStoreContext.Provider value={store}>
      <BotsContext.Provider value={value}>{children}</BotsContext.Provider>
    </BotsStoreContext.Provider>
  );
};
