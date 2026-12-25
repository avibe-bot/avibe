// 通讯录 (Contacts) container: reads partners via `useBots()`, the active partner's card via
// `GET /api/bots/<handle>/card`, global wait counts via `GET /api/harness/waits/counts`,
// and—strictly when `/api/session` carries `letters: true` for owners—friends, requests,
// blocked entries, dealings, and partner mailboxes via `workbench/letters/`.
// Non-partner cards (requests, friend, sent, blocked) live in `/contacts?...` search params so
// browser/system Back works natively on phones and desktops without adding new top-level routes.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { Plus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ApiError, useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { HarnessWaitsCounts } from '@/lib/apiClient/types';
import { nextBotActivityReadOrder } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '@/lib/mobileProjectsListMemory';
import { isSettingsEntryPath, settingsOverlayContinuationState } from '@/lib/settingsOverlay';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useMinute } from '@/lib/useMinute';

import { CapabilityTabs } from '../CapabilityTabs';
import type { FriendKnownKind, LetterSentRequest } from '../letters/friendsApi';
import { PartnerMailbox } from '../letters/PartnerMailbox';
import { useFriends } from '../letters/useFriends';
import { useFriendsCount } from '../letters/useFriendsCount';
import { AddFriendDialog } from './AddFriendDialog';
import { BlockedCardView } from './BlockedCardView';
import {
  CONTACTS_ROSTER_RETRY_MS,
  buildPartnerListRows,
  contactCardPath,
  createGatheredRefresh,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
  selectNewerActivity,
  type GatheredRefresh,
  type TimedBotCard,
} from './contactsModel';
import { ContactsPageView } from './ContactsPageView';
import { FriendCardView } from './FriendCardView';
import { FriendRequestsView } from './FriendRequestsView';
import {
  buildBlockedRows,
  buildFriendAndSentRows,
  buildPartnerDealings,
  resolveContactsHeaderStateWithFriends,
  type FriendListRowModel,
} from './friendsModel';
import { PartnerCardView } from './PartnerCardView';
import { CardWaitRow } from '../waits/CardWaitRow';
import { SentRequestCardView } from './SentRequestCardView';

type FriendsDetailSelection =
  | { kind: 'requests' }
  | { kind: 'friend'; id: string }
  | { kind: 'sent'; id: string }
  | { kind: 'blocked'; id: string };

function readFriendsDetailFromSearch(search: string): FriendsDetailSelection | null {
  const params = new URLSearchParams(search);
  if (params.get('view') === 'requests') return { kind: 'requests' };
  const friendId = params.get('friend');
  if (friendId) return { kind: 'friend', id: friendId };
  const sentId = params.get('sent');
  if (sentId) return { kind: 'sent', id: sentId };
  const blockedId = params.get('blocked');
  if (blockedId) return { kind: 'blocked', id: blockedId };
  return null;
}

function readContactsListDepth(state: unknown): number {
  if (!state || typeof state !== 'object') return 0;
  const raw = state as { contactsListDepth?: unknown; fromContactsList?: unknown };
  if (typeof raw.contactsListDepth === 'number' && Number.isInteger(raw.contactsListDepth) && raw.contactsListDepth > 0) {
    return raw.contactsListDepth;
  }
  return raw.fromContactsList === true ? 1 : 0;
}

function friendsDetailPath(selection: FriendsDetailSelection): string {
  if (selection.kind === 'requests') return '/contacts?view=requests';
  return `/contacts?${selection.kind}=${encodeURIComponent(selection.id)}`;
}

function scrollOwner(root: HTMLElement | null): HTMLElement | null {
  if (!root) return null;
  const shell = root.closest<HTMLElement>(`#${APP_SHELL_SCROLL_ID}`);
  if (shell && getComputedStyle(shell).overflowY !== 'visible') return shell;
  return root.ownerDocument.scrollingElement as HTMLElement | null;
}

function isPageHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden';
}

function isBotNotFoundError(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.code === 'bot_not_found');
}

// Per-history-entry phone list scroll position so Back from a card restores the exact spot.
const savedPhoneListScrollByKey = new Map<string, number>();

export function ContactsPage({
  handle: propHandle,
}: {
  /** Optional explicit partner handle; defaults to the `:handle` route parameter. */
  handle?: string;
} = {}) {
  const { t } = useTranslation();
  const api = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const params = useParams<{ handle?: string }>();
  const isDesktop = useIsDesktop();
  const { capabilities, letters } = useInstanceAuthorization();
  const {
    bots,
    loaded: botsLoaded,
    listed: botsListed,
    rosterReadOrder = 0,
    botForHandle,
    displayName,
    holdOrder,
    refresh: refreshBots,
  } = useBots();
  const minute = useMinute();
  const now = minute * 60_000;

  const canManageOwner = capabilities.is_instance_owner === true;
  const canReadBots = capabilities.can_read_instance === true || canManageOwner;
  const canReadWaits = capabilities.can_chat === true;
  const canReadRunning = capabilities.can_use_agents === true;
  const lettersEnabled = letters === true && canManageOwner;

  // Friends hooks: both short-circuit cleanly with zero requests when `letters !== true`.
  const friendsCountState = useFriendsCount();
  const friendsState = useFriends();

  const [addDialogOpen, setAddDialogOpen] = useState(false);
  // Holds just-created sent entries so opening one while the big list read is still unread
  // displays the real entry instead of claiming it is gone.
  const [recentlyCreatedSent, setRecentlyCreatedSent] = useState<Record<string, LetterSentRequest>>({});

  const routeHandle = propHandle ?? params.handle ?? null;
  const activeFriendsDetail = useMemo(
    () => (lettersEnabled && routeHandle === null ? readFriendsDetailFromSearch(location.search) : null),
    [lettersEnabled, routeHandle, location.search],
  );
  const detailOpen = routeHandle !== null || activeFriendsDetail !== null;
  const effectiveHandle = routeHandle;

  const mountedRef = useRef(true);
  const activeFriendsDetailRef = useRef(activeFriendsDetail);
  useEffect(() => {
    activeFriendsDetailRef.current = activeFriendsDetail;
  }, [activeFriendsDetail]);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeFriendsDetailRef.current = null;
    };
  }, []);

  // Hold the partners list order whenever a mouse pointer hovers or a finger touches it.
  const [pointerHeld, setPointerHeld] = useState(false);
  useEffect(() => (pointerHeld ? holdOrder() : undefined), [pointerHeld, holdOrder]);

  // Manage phone scroll: detail opens at top (0), Back restores the list's previous position.
  const rootRef = useRef<HTMLDivElement | null>(null);
  const savePhoneScroll = useCallback(() => {
    const owner = scrollOwner(rootRef.current);
    if (!owner) return;
    savedPhoneListScrollByKey.set(location.key, owner.scrollTop);
    if (savedPhoneListScrollByKey.size > 20) {
      const oldest = savedPhoneListScrollByKey.keys().next().value;
      if (oldest !== undefined) savedPhoneListScrollByKey.delete(oldest);
    }
  }, [location.key]);

  useLayoutEffect(() => {
    if (isDesktop) return;
    const owner = scrollOwner(rootRef.current);
    if (!owner) return;
    if (detailOpen) {
      writeAppShellScrollTop(owner, 0);
      const frame = requestAnimationFrame(() => writeAppShellScrollTop(owner, 0));
      return () => cancelAnimationFrame(frame);
    }
    const saved = savedPhoneListScrollByKey.get(location.key);
    if (saved === undefined) return;
    savedPhoneListScrollByKey.delete(location.key);
    writeAppShellScrollTop(owner, saved);
    const frame = requestAnimationFrame(() => writeAppShellScrollTop(owner, saved));
    return () => cancelAnimationFrame(frame);
  }, [isDesktop, detailOpen, location.key, bots.length]);

  const botsRef = useRef(bots);
  const botsListedRef = useRef(botsListed);
  const rosterReadOrderRef = useRef(rosterReadOrder);
  const refreshBotsRef = useRef(refreshBots);
  useEffect(() => {
    botsRef.current = bots;
    botsListedRef.current = botsListed;
    rosterReadOrderRef.current = rosterReadOrder;
    refreshBotsRef.current = refreshBots;
  }, [bots, botsListed, rosterReadOrder, refreshBots]);

  // ----- Waits counts (`GET /api/harness/waits/counts`) -----
  const [waitsCounts, setWaitsCounts] = useState<HarnessWaitsCounts | null>(null);
  const [waitsSettled, setWaitsSettled] = useState(false);
  const [waitsCountsStale, setWaitsCountsStale] = useState(false);
  const waitsReqRef = useRef(0);

  const fetchWaitsCounts = useCallback(async () => {
    if (!canReadWaits || isPageHidden()) return;
    const req = ++waitsReqRef.current;
    try {
      const result = await api.getHarnessWaitsCounts({ cache: false, handleError: false });
      if (req !== waitsReqRef.current) return;
      if (result.ok) {
        setWaitsCounts(result.counts);
        setWaitsCountsStale(false);
      } else {
        setWaitsCountsStale(true);
      }
    } catch {
      if (req !== waitsReqRef.current) return;
      // Keep the last known number in the row; hide the stale header state line.
      setWaitsCountsStale(true);
    } finally {
      if (req === waitsReqRef.current) setWaitsSettled(true);
    }
  }, [api, canReadWaits]);

  // ----- Active partner card (`GET /api/bots/<handle>/card`) -----
  const [cardsByHandle, setCardsByHandle] = useState<Record<string, TimedBotCard>>({});
  const [cardNotFoundByHandle, setCardNotFoundByHandle] = useState<Record<string, boolean>>({});
  const [cardErrorByHandle, setCardErrorByHandle] = useState<Record<string, string | null>>({});
  const cardReqRef = useRef(0);
  const cardsRef = useRef(cardsByHandle);
  const effectiveHandleRef = useRef(effectiveHandle);
  useEffect(() => {
    cardsRef.current = cardsByHandle;
    effectiveHandleRef.current = effectiveHandle;
  }, [cardsByHandle, effectiveHandle]);

  const fetchPartnerCard = useCallback(async (handle: string) => {
    if (!canReadBots || isPageHidden()) return;
    const req = ++cardReqRef.current;
    const requestedOrder = nextBotActivityReadOrder();
    try {
      const card = await api.getBotCard(handle, { cache: false, handleError: false });
      if (req !== cardReqRef.current) return;
      setCardsByHandle((prev) => ({ ...prev, [handle]: { card, requestedOrder } }));
      setCardNotFoundByHandle((prev) => (prev[handle] ? { ...prev, [handle]: false } : prev));
      setCardErrorByHandle((prev) => (prev[handle] ? { ...prev, [handle]: null } : prev));
    } catch (err) {
      if (req !== cardReqRef.current) return;
      if (isBotNotFoundError(err)) {
        setCardNotFoundByHandle((prev) => (prev[handle] ? prev : { ...prev, [handle]: true }));
        setCardsByHandle((prev) => {
          if (!(handle in prev)) return prev;
          const next = { ...prev };
          delete next[handle];
          return next;
        });
        setCardErrorByHandle((prev) => (prev[handle] ? { ...prev, [handle]: null } : prev));
      } else {
        setCardErrorByHandle((prev) => ({ ...prev, [handle]: t('contacts.card.loadFailed') }));
      }
    }
  }, [api, canReadBots, t]);

  // ----- Gathered refreshers: one for waits counts, ONE shared gatherer for roster + card -----
  const waitsGatherRef = useRef<GatheredRefresh | null>(null);
  const partnerGatherRef = useRef<GatheredRefresh | null>(null);
  const pendingPartnerRef = useRef({ roster: false, card: false });

  const schedulePartnerRead = useCallback((what: { roster?: boolean; card?: boolean }) => {
    if (what.roster) pendingPartnerRef.current.roster = true;
    if (what.card) pendingPartnerRef.current.card = true;
    partnerGatherRef.current?.request();
  }, []);

  const noteDirectCardRead = useCallback(() => {
    pendingPartnerRef.current.card = false;
    if (!pendingPartnerRef.current.roster) {
      partnerGatherRef.current?.noteDirectRun();
    }
  }, []);

  useEffect(() => {
    const waitsGather = createGatheredRefresh(() => {
      void fetchWaitsCounts();
    });
    const partnerGather = createGatheredRefresh(() => {
      const { roster, card } = pendingPartnerRef.current;
      pendingPartnerRef.current = { roster: false, card: false };
      if (roster) void refreshBotsRef.current?.();
      if (card) {
        const handle = effectiveHandleRef.current;
        if (handle) void fetchPartnerCard(handle);
      }
    });
    waitsGatherRef.current = waitsGather;
    partnerGatherRef.current = partnerGather;

    return () => {
      waitsGather.dispose();
      partnerGather.dispose();
      waitsGatherRef.current = null;
      partnerGatherRef.current = null;
      pendingPartnerRef.current = { roster: false, card: false };
    };
  }, [fetchWaitsCounts, fetchPartnerCard]);

  // Initial read of waits counts on open (deferred if page starts hidden).
  useEffect(() => {
    if (!canReadWaits) {
      waitsReqRef.current += 1;
      return;
    }
    if (isPageHidden()) {
      waitsGatherRef.current?.request();
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      waitsGatherRef.current?.noteDirectRun();
      void fetchWaitsCounts();
    });
    return () => {
      cancelled = true;
    };
  }, [canReadWaits, fetchWaitsCounts]);

  // Initial read of active partner card when opened or switched.
  useEffect(() => {
    if (!effectiveHandle || !canReadBots) {
      cardReqRef.current += 1;
      return;
    }
    if (isPageHidden()) {
      schedulePartnerRead({ card: true });
      return;
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      noteDirectCardRead();
      void fetchPartnerCard(effectiveHandle);
    });
    return () => {
      cancelled = true;
    };
  }, [effectiveHandle, canReadBots, fetchPartnerCard, noteDirectCardRead, schedulePartnerRead]);

  // Retry an unreadable roster once a minute while visible.
  useEffect(() => {
    if (!canReadBots || !botsLoaded || botsListed) return;
    const timer = window.setInterval(() => {
      if (!isPageHidden()) {
        void refreshBotsRef.current?.();
      }
    }, CONTACTS_ROSTER_RETRY_MS);
    return () => window.clearInterval(timer);
  }, [canReadBots, botsLoaded, botsListed]);

  // ----- Live workbench events & foreground visibility refresh -----
  useEffect(() => {
    if (!canReadBots) return;

    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        if (canReadWaits) waitsGatherRef.current?.request();
        schedulePartnerRead({ roster: true, card: Boolean(effectiveHandleRef.current) });
      },
      onBotsChanged: ({ handle }) => {
        const active = effectiveHandleRef.current;
        if (active && (!handle || handle === active)) {
          schedulePartnerRead({ card: true });
        }
      },
      onDefinitionsUpdated: () => {
        if (!canReadWaits) return;
        waitsGatherRef.current?.request();
        if (effectiveHandleRef.current) schedulePartnerRead({ card: true });
      },
      onRunsUpdated: () => {
        if (!canReadRunning || !effectiveHandleRef.current) return;
        schedulePartnerRead({ card: true });
      },
      onSessionStatus: ({ session_id: sessionId, agent_status: status }) => {
        const partner = botsRef.current.find((b) => b.session_id === sessionId);
        if (!partner) return;
        const effectiveActivity = selectNewerActivity(
          partner,
          rosterReadOrderRef.current,
          cardsRef.current[partner.handle],
        );
        const shownFailed = effectiveActivity.last_turn_failed === true;
        if (status === 'failed' || (status === 'idle' && shownFailed)) {
          schedulePartnerRead({
            roster: true,
            card: effectiveHandleRef.current === partner.handle,
          });
        }
      },
    });

    const onVisibilityChange = () => {
      if (isPageHidden()) return;
      if (canReadWaits) waitsGatherRef.current?.onVisible(true);
      const needsCard = Boolean(effectiveHandleRef.current);
      const needsRoster = !botsListedRef.current || pendingPartnerRef.current.roster;
      if (needsCard) pendingPartnerRef.current.card = true;
      if (needsRoster) pendingPartnerRef.current.roster = true;
      partnerGatherRef.current?.onVisible(needsCard || needsRoster);
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, canReadBots, canReadWaits, canReadRunning, schedulePartnerRead]);

  // ----- Navigation handlers -----
  const handleNavigate = useCallback(
    (href: string) => {
      if (isSettingsEntryPath(href)) {
        navigate(href, { state: settingsOverlayContinuationState(location) });
        return;
      }
      navigate(href);
    },
    [location, navigate],
  );

  const currentListDepth = readContactsListDepth(location.state);
  const currentListDepthRef = useRef(currentListDepth);
  const isDesktopRef = useRef(isDesktop);
  useEffect(() => {
    currentListDepthRef.current = currentListDepth;
    isDesktopRef.current = isDesktop;
  }, [currentListDepth, isDesktop]);

  const nextCardHistoryState = useCallback((): { contactsListDepth: number } | undefined => {
    if (!detailOpen) return { contactsListDepth: 1 };
    if (currentListDepth > 0) return { contactsListDepth: currentListDepth + 1 };
    return undefined;
  }, [currentListDepth, detailOpen]);

  const handleSelectPartner = useCallback(
    (handle: string) => {
      if (handle === effectiveHandle) {
        if (canReadBots && !isPageHidden()) {
          noteDirectCardRead();
          void fetchPartnerCard(handle);
        }
        return;
      }
      if (!isDesktop && !detailOpen) savePhoneScroll();
      const state = nextCardHistoryState();
      navigate(contactCardPath(handle), state ? { state } : undefined);
    },
    [
      canReadBots,
      detailOpen,
      effectiveHandle,
      fetchPartnerCard,
      isDesktop,
      navigate,
      nextCardHistoryState,
      noteDirectCardRead,
      savePhoneScroll,
    ],
  );

  const openFriendsDetail = useCallback(
    (selection: FriendsDetailSelection) => {
      const targetPath = friendsDetailPath(selection);
      const currentPath = `${location.pathname}${location.search}`;
      if (targetPath === currentPath) return;
      if (!isDesktop && !detailOpen) savePhoneScroll();
      const state = nextCardHistoryState();
      navigate(targetPath, state ? { state } : undefined);
    },
    [
      detailOpen,
      isDesktop,
      location.pathname,
      location.search,
      navigate,
      nextCardHistoryState,
      savePhoneScroll,
    ],
  );

  const handleSelectOutsideFriend = useCallback(
    (row: FriendListRowModel) => {
      openFriendsDetail({ kind: row.kind, id: row.id });
    },
    [openFriendsDetail],
  );

  const handleSelectBlocked = useCallback(
    (id: string) => {
      openFriendsDetail({ kind: 'blocked', id });
    },
    [openFriendsDetail],
  );

  const handleOpenKnown = useCallback(
    (target: { kind: FriendKnownKind; id: string }) => {
      if (target.kind === 'request') {
        openFriendsDetail({ kind: 'requests' });
      } else {
        openFriendsDetail({ kind: target.kind, id: target.id });
      }
    },
    [openFriendsDetail],
  );

  const handleBack = useCallback(() => {
    if (currentListDepth > 0) {
      navigate(-currentListDepth);
      return;
    }
    navigate('/contacts', { replace: true });
  }, [currentListDepth, navigate]);

  const resolveBotName = useCallback(
    (handle: string): string => {
      const found = botForHandle(handle);
      return found ? displayName(found) : handle;
    },
    [botForHandle, displayName],
  );

  // ----- Build pure view models -----
  const rosterUnavailable = canReadBots && botsLoaded && !botsListed;
  const listError = rosterUnavailable ? t('contacts.list.loadFailed') : null;

  const partnerRows = useMemo(
    () =>
      buildPartnerListRows(bots, t, now, {
        includeRole: canManageOwner,
        rosterReadOrder,
        cardsByHandle,
      }),
    [bots, t, now, canManageOwner, rosterReadOrder, cardsByHandle],
  );

  const outsideFriends = useMemo(
    () =>
      lettersEnabled && friendsState.available
        ? buildFriendAndSentRows(friendsState.friends, friendsState.sent, t, now, resolveBotName)
        : [],
    [lettersEnabled, friendsState.available, friendsState.friends, friendsState.sent, t, now, resolveBotName],
  );

  const blockedRows = useMemo(
    () =>
      lettersEnabled && friendsState.available
        ? buildBlockedRows(friendsState.blocked, t)
        : [],
    [lettersEnabled, friendsState.available, friendsState.blocked, t],
  );

  // Prefer the full snapshot's count once loaded (so optimistic answer updates reflect immediately),
  // falling back to the lightweight count hook (`useFriendsCount`).
  // By contract, `not_paired`, `pair_again`, and `not_offered` mean "nothing there" (0), not unknown.
  const waitingRequestsCount: number | null = useMemo(() => {
    if (!lettersEnabled) return null;
    if (friendsState.loaded) {
      if (friendsState.available) {
        return friendsState.requests.length + friendsState.proposals.length;
      }
      if (friendsState.reason !== null) return 0;
    }
    if (friendsCountState.loaded) {
      if (friendsCountState.available) {
        return friendsCountState.waiting;
      }
      if (friendsCountState.reason !== null) return 0;
    }
    return null;
  }, [
    lettersEnabled,
    friendsState.loaded,
    friendsState.available,
    friendsState.reason,
    friendsState.requests.length,
    friendsState.proposals.length,
    friendsCountState.loaded,
    friendsCountState.available,
    friendsCountState.reason,
    friendsCountState.waiting,
  ]);

  const activeWaitsCounts = canReadWaits ? waitsCounts : null;
  const activeWaitsStale = canReadWaits && waitsCountsStale;
  const activeWaitsLoading = canReadWaits && !waitsSettled && waitsCounts === null;

  const headerState = useMemo(
    () =>
      resolveContactsHeaderStateWithFriends({
        waitsCounts: activeWaitsCounts,
        canReadWaits,
        waitsStale: activeWaitsStale,
        lettersEnabled,
        waitingRequests: waitingRequestsCount,
        t,
      }),
    [activeWaitsCounts, canReadWaits, activeWaitsStale, lettersEnabled, waitingRequestsCount, t],
  );

  const waitsRow = useMemo(
    () => resolveWaitsRowSummary(activeWaitsCounts, canReadWaits, t, { loading: activeWaitsLoading }),
    [activeWaitsCounts, canReadWaits, t, activeWaitsLoading],
  );

  const requestsRow =
    lettersEnabled && waitingRequestsCount !== null && waitingRequestsCount > 0
      ? {
          count: waitingRequestsCount,
          selected: isDesktop && activeFriendsDetail?.kind === 'requests',
          onOpen: () => openFriendsDetail({ kind: 'requests' }),
        }
      : null;

  const friendsListLoadError =
    lettersEnabled && friendsState.loadError && !friendsState.loaded
      ? t('contacts.mailFriends.listLoadFailed')
      : null;

  // Scene book-first-day: keep the invite hint until an outside (non-own) friend or sent request exists.
  const hasOutsideNonOwnFriend =
    friendsState.friends.some((f) => f.same_owner !== true) || friendsState.sent.length > 0;
  const inviteHint =
    lettersEnabled &&
    friendsState.loaded &&
    !friendsState.loadError &&
    friendsState.available &&
    !hasOutsideNonOwnFriend
      ? t('contacts.mailFriends.inviteHint')
      : null;

  const headerActions = lettersEnabled ? (
    <Button type="button" variant="secondary" size="xs" onClick={() => setAddDialogOpen(true)}>
      <Plus aria-hidden="true" className="size-3.5" />
      {t('contacts.mailFriends.addButton')}
    </Button>
  ) : undefined;

  const activePartner = effectiveHandle ? botForHandle(effectiveHandle) ?? null : null;
  const activeCardEntry = effectiveHandle ? cardsByHandle[effectiveHandle] ?? null : null;
  const activeCardNotFound = Boolean(effectiveHandle && cardNotFoundByHandle[effectiveHandle]);
  const activeCardError = effectiveHandle ? cardErrorByHandle[effectiveHandle] ?? null : null;
  const activeCardLoading =
    effectiveHandle !== null &&
    canReadBots &&
    activeCardEntry === null &&
    !activeCardNotFound &&
    activeCardError === null;

  const partnerCardModel = useMemo(() => {
    if (!activePartner) return null;
    return resolvePartnerCardModel({
      partner: activePartner,
      cardEntry: activeCardEntry,
      rosterReadOrder,
      canEditSettings: canManageOwner,
      canReadRole: canManageOwner,
      canReadWaits,
      canReadRunning,
      t,
      now,
    });
  }, [
    activePartner,
    activeCardEntry,
    rosterReadOrder,
    canManageOwner,
    canReadWaits,
    canReadRunning,
    t,
    now,
  ]);

  const partnerDealings = useMemo(
    () =>
      lettersEnabled && friendsState.available && activePartner
        ? buildPartnerDealings(activePartner.handle, friendsState.friends, t, now)
        : [],
    [lettersEnabled, friendsState.available, activePartner, friendsState.friends, t, now],
  );

  const clearDetailIfMatching = useCallback(
    (id: string) => {
      if (!mountedRef.current) return;
      const cur = activeFriendsDetailRef.current;
      if (cur && cur.kind !== 'requests' && cur.id === id) {
        const depth = currentListDepthRef.current;
        if (!isDesktopRef.current && depth > 0) {
          navigate(-depth);
        } else {
          navigate('/contacts', { replace: true });
        }
      }
    },
    [navigate],
  );

  const handleRemoveFriend = useCallback(
    async (id: string) => {
      const res = await friendsState.removeFriend(id);
      if (res.ok) clearDetailIfMatching(id);
      return res;
    },
    [clearDetailIfMatching, friendsState],
  );

  const handleWithdrawSent = useCallback(
    async (id: string) => {
      const res = await friendsState.withdrawSent(id);
      if (res.ok) {
        setRecentlyCreatedSent((prev) => {
          if (!(id in prev)) return prev;
          const next = { ...prev };
          delete next[id];
          return next;
        });
        clearDetailIfMatching(id);
      }
      return res;
    },
    [clearDetailIfMatching, friendsState],
  );

  const handleUnblockFriend = useCallback(
    async (id: string) => {
      const res = await friendsState.unblockFriend(id);
      if (res.ok) clearDetailIfMatching(id);
      return res;
    },
    [clearDetailIfMatching, friendsState],
  );

  const friendsFirstLoadPending = friendsState.loading && !friendsState.loaded;
  const friendsUnreadError = !friendsState.loaded && friendsState.loadError;

  // An entry keeps ONE id across its whole friendship (`sent` <-> `friends`), so an open
  // card follows the id seamlessly when a waiting request becomes a friend (or vice versa).
  let resolvedOutsideKind: 'friend' | 'sent' | 'blocked' | null = null;
  let detail = null;
  if (effectiveHandle) {
    const emailSlot =
      lettersEnabled && activePartner && !activeCardNotFound ? (
        <PartnerMailbox
          bot={activePartner.handle}
          partnerName={partnerCardModel?.displayName}
          onNavigate={handleNavigate}
        />
      ) : null;
    detail = (
      <PartnerCardView
        model={activeCardNotFound ? null : partnerCardModel}
        loading={activeCardLoading || (!botsLoaded && !activePartner)}
        notFound={activeCardNotFound || (botsListed && !activePartner)}
        error={activePartner ? activeCardError : listError ?? activeCardError}
        onBack={!isDesktop && detailOpen ? handleBack : undefined}
        onNavigate={handleNavigate}
        emailSlot={emailSlot}
        renderWaitRow={(wait) => <CardWaitRow wait={wait} />}
        dealings={partnerDealings}
        onSelectDealingFriend={(friendId) => openFriendsDetail({ kind: 'friend', id: friendId })}
      />
    );
  } else if (activeFriendsDetail?.kind === 'requests') {
    detail = (
      <FriendRequestsView
        requests={friendsState.requests}
        proposals={friendsState.proposals}
        cannotCheck={friendsState.cannotCheck}
        loaded={friendsState.loaded}
        loading={friendsFirstLoadPending}
        error={friendsState.loadError ? t('contacts.mailFriends.requests.loadFailed') : null}
        now={now}
        resolveBotName={resolveBotName}
        isPending={friendsState.isPending}
        onAgreeRequest={(id) => friendsState.answerRequest({ id, answer: 'agree' })}
        onBlockRequest={(id) => friendsState.answerRequest({ id, answer: 'block' })}
        onAnswerProposal={(input) => friendsState.answerProposal(input)}
        onBack={!isDesktop ? handleBack : undefined}
      />
    );
  } else if (activeFriendsDetail?.kind === 'friend' || activeFriendsDetail?.kind === 'sent') {
    const friendMatch = friendsState.friends.find((item) => item.id === activeFriendsDetail.id) ?? null;
    const sentMatch =
      friendsState.sent.find((item) => item.id === activeFriendsDetail.id) ??
      (!friendsState.loaded ? recentlyCreatedSent[activeFriendsDetail.id] ?? null : null);
    const showAsFriend =
      activeFriendsDetail.kind === 'friend' ? Boolean(friendMatch || !sentMatch) : Boolean(!sentMatch && friendMatch);
    if (showAsFriend) {
      resolvedOutsideKind = 'friend';
      detail = (
        <FriendCardView
          key={activeFriendsDetail.id}
          friend={friendMatch}
          pending={friendsState.isPending(activeFriendsDetail.id)}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          now={now}
          resolveBotName={resolveBotName}
          botForHandle={botForHandle}
          onSelectPartner={handleSelectPartner}
          onEditFriend={friendsState.editFriend}
          onRemoveFriend={handleRemoveFriend}
          onBack={!isDesktop ? handleBack : undefined}
        />
      );
    } else {
      resolvedOutsideKind = 'sent';
      detail = (
        <SentRequestCardView
          key={activeFriendsDetail.id}
          sent={sentMatch}
          pending={friendsState.isPending(activeFriendsDetail.id)}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          now={now}
          resolveBotName={resolveBotName}
          onWithdraw={handleWithdrawSent}
          onSendAgain={(input) => friendsState.againSent(input)}
          onBack={!isDesktop ? handleBack : undefined}
        />
      );
    }
  } else if (activeFriendsDetail?.kind === 'blocked') {
    resolvedOutsideKind = 'blocked';
    const found = friendsState.blocked.find((item) => item.id === activeFriendsDetail.id) ?? null;
    detail = (
      <BlockedCardView
        key={activeFriendsDetail.id}
        entry={found}
        pending={friendsState.isPending(activeFriendsDetail.id)}
        loading={friendsFirstLoadPending}
        unreadError={friendsUnreadError}
        now={now}
        onUnblock={handleUnblockFriend}
        onBack={!isDesktop ? handleBack : undefined}
      />
    );
  }

  const selectedOutsideKey =
    isDesktop && activeFriendsDetail && activeFriendsDetail.kind !== 'requests' && resolvedOutsideKind
      ? `${resolvedOutsideKind}:${activeFriendsDetail.id}`
      : null;

  return (
    <div ref={rootRef}>
      <ContactsPageView
        topStrip={<CapabilityTabs />}
        headerState={headerState}
        headerActions={headerActions}
        requestsRow={requestsRow}
        partners={partnerRows}
        outsideFriends={outsideFriends}
        blocked={blockedRows}
        inviteHint={inviteHint}
        friendsLoadError={friendsListLoadError}
        partnersLoading={!botsLoaded}
        listError={listError}
        waitsRow={waitsRow}
        selectedHandle={isDesktop ? effectiveHandle : null}
        selectedOutsideKey={selectedOutsideKey}
        detailOpen={detailOpen}
        detail={detail}
        onSelectPartner={handleSelectPartner}
        onSelectOutsideFriend={handleSelectOutsideFriend}
        onSelectBlocked={handleSelectBlocked}
        onNavigate={handleNavigate}
        onPartnersPointerHoldChange={setPointerHeld}
      />
      {lettersEnabled ? (
        <AddFriendDialog
          open={addDialogOpen}
          onOpenChange={setAddDialogOpen}
          submitting={friendsState.adding}
          onFindFriend={friendsState.findFriend}
          onAddFriend={friendsState.addFriend}
          onAdded={(entry) => {
            setRecentlyCreatedSent((prev) => ({ ...prev, [entry.id]: entry }));
            openFriendsDetail({ kind: 'sent', id: entry.id });
          }}
          onOpenKnown={handleOpenKnown}
          onNavigate={handleNavigate}
        />
      ) : null}
    </div>
  );
}
