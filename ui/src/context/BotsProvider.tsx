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
  type Bot,
  type BotLimit,
  type MainBotUnavailableCode,
} from '../lib/bots';
import { setVoiceVocabulary } from '../lib/voiceVocabulary';

const EMPTY_STATUS_BY_SESSION: Record<string, BotRuntimeStatus> = {};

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
  const pendingStatusReconcileRef = useRef(false);
  const sessionIdsRef = useRef<Set<string>>(new Set());
  const streamLiveRef = useRef(false);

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
    if (!canRead) return;
    if (options?.refreshStatuses) pendingStatusReconcileRef.current = true;
    const read = ++readRef.current;
    const readOrder = nextBotActivityReadOrder();
    try {
      const { bots: next, limit, main_bot_unavailable: unavailable } = await api.listBots({ cache: false });
      if (read !== readRef.current) return;
      const refreshStatuses = pendingStatusReconcileRef.current;
      pendingStatusReconcileRef.current = false;
      const nextUnavailable = canManage ? (unavailable ?? null) : null;
      notePartnerSessions(next);
      setBots(next);
      orderRef.current = next.map((bot) => bot.handle);
      setLimit(canManage ? limit : null);
      setMainBotUnavailable(nextUnavailable);
      setDenied(false);
      setListed(true);
      setRosterReadOrder(readOrder);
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
      if (!canManage && err instanceof ApiError && err.status === 403) {
        pendingStatusReconcileRef.current = false;
        notePartnerSessions([]);
        setBots([]);
        orderRef.current = [];
        sessionIdsRef.current = new Set();
        setMainBotUnavailable(null);
        setListed(false);
        setDenied(true);
      }
      // Keep the last list on transient errors: a failed refetch is not "no Bots".
    } finally {
      if (read === readRef.current) setLoaded(true);
    }
  }, [api, canRead, canManage, readStatuses]);

  useEffect(() => {
    if (!canRead) {
      // A reader who cannot read the instance gets nothing (the value below withholds
      // it), and a read still in flight for an earlier session is dropped.
      readRef.current += 1;
      pendingStatusReconcileRef.current = false;
      sessionIdsRef.current = new Set();
      return;
    }
    // Reset any prior server refusal when authorization changes, then read.
    queueMicrotask(() => {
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
  }, [api, canRead, refresh, readStatuses]);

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
  // Who manages them sees Bots from first paint; a viewer waits for GET /api/bots to confirm
  // the backend serves them to viewers (so a 403 on an older server degrades cleanly).
  const enabled = canManage || (canRead && roster.listed && !roster.denied);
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
