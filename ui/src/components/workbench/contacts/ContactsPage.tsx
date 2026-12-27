// 通讯录 (Contacts) container: reads partners via `useBots()`, the active partner's card via
// `GET /api/bots/<handle>/card`, global wait counts via `GET /api/harness/waits/counts`,
// read-only open partner addresses for managers/viewers from `card.addresses`, and—strictly when
// `/api/session` carries `letters: true` for owners—friends, requests, blocked entries, quiet mail,
// dealings, and partner mailboxes via `workbench/letters/`.
// Non-partner views live in `/contacts?...` search params so browser/system Back works natively on
// phones and desktops without adding new top-level routes.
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
import type { QuietBoxKind, QuietSender } from '../letters/quietMailApi';
import { useFriends } from '../letters/useFriends';
import { useFriendsCount } from '../letters/useFriendsCount';
import { useHasOpenMailbox, useQuietMail } from '../letters/useQuietMail';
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
import { ExchangedLetterView } from './ExchangedLetterView';
import { FriendCardView } from './FriendCardView';
import { FriendRequestsView } from './FriendRequestsView';
import {
  buildBlockedRows,
  buildFriendAndSentRows,
  buildPartnerDealings,
  resolveContactsHeaderStateWithFriends,
  type FriendListRowModel,
} from './friendsModel';
import { PartnerAddressesReadOnly } from './PartnerAddressesReadOnly';
import { PartnerCardView } from './PartnerCardView';
import { QuietBoxView } from './QuietBoxView';
import { QuietLetterView } from './QuietLetterView';
import { CardWaitRow } from '../waits/CardWaitRow';
import { SentRequestCardView } from './SentRequestCardView';

type FriendsDetailSelection =
  | { kind: 'requests' }
  | { kind: 'quiet'; box: QuietBoxKind; senderId: string | null }
  | { kind: 'letter'; box: QuietBoxKind; id: string; senderId: string | null; fromOlder?: boolean }
  | { kind: 'exchanged'; id: string; bot: string; at: string | null }
  | { kind: 'friend'; id: string }
  | { kind: 'sent'; id: string }
  | { kind: 'blocked'; id: string };

function readFriendsDetailFromSearch(search: string): FriendsDetailSelection | null {
  const params = new URLSearchParams(search);
  const view = params.get('view');
  if (view === 'requests') return { kind: 'requests' };
  if (view === 'quiet' || view === 'strangers') {
    const sender = params.get('sender');
    return { kind: 'quiet', box: view, senderId: sender || null };
  }
  const strangerId = params.get('stranger');
  const letterId = strangerId || params.get('letter');
  if (letterId) {
    const sender = params.get('sender');
    return {
      kind: 'letter',
      box: strangerId ? 'strangers' : 'quiet',
      id: letterId,
      senderId: sender || null,
      fromOlder: params.get('fromOlder') === '1',
    };
  }
  const friendId = params.get('friend');
  const bot = params.get('with');
  if (friendId && bot) return { kind: 'exchanged', id: friendId, bot, at: params.get('at') || null };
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
  if (selection.kind === 'quiet') {
    return selection.senderId
      ? `/contacts?view=${selection.box}&sender=${encodeURIComponent(selection.senderId)}`
      : `/contacts?view=${selection.box}`;
  }
  if (selection.kind === 'letter') {
    const qs = new URLSearchParams({ [selection.box === 'strangers' ? 'stranger' : 'letter']: selection.id });
    if (selection.senderId) qs.set('sender', selection.senderId);
    if (selection.fromOlder) qs.set('fromOlder', '1');
    return `/contacts?${qs.toString()}`;
  }
  if (selection.kind === 'exchanged') {
    const qs = new URLSearchParams({ friend: selection.id, with: selection.bot });
    if (selection.at) qs.set('at', selection.at);
    return `/contacts?${qs.toString()}`;
  }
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

function focusBySelectorOrFallback(
  root: HTMLElement | null,
  selector: string | null,
  fallbackSelector: string,
): void {
  if (!root) return;
  if (selector) {
    const target = root.querySelector<HTMLElement>(selector);
    const focusable = target?.closest<HTMLElement>('button, a, [tabindex]') ?? target;
    if (focusable) {
      focusable.focus();
      return;
    }
  }
  root.querySelector<HTMLElement>(fallbackSelector)?.focus({ preventScroll: true });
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

  const canManage = capabilities.can_manage_instance === true;
  const isOwner = capabilities.is_instance_owner === true; // Letters alone, until they open too.
  const canReadBots = capabilities.can_read_instance === true || canManage;
  const canReadWaits = capabilities.can_chat === true;
  const canReadRunning = capabilities.can_use_agents === true;
  const lettersEnabled = letters === true && isOwner;

  // Friends & quiet mail hooks: all short-circuit with zero requests when `letters !== true` or non-owner.
  const friendsCountState = useFriendsCount();
  const friendsState = useFriends();
  const quietState = useQuietMail();
  const strangersState = useQuietMail('strangers');
  const openMailboxState = useHasOpenMailbox();

  const [addDialogOpen, setAddDialogOpen] = useState(false);
  // A new draft each time it opens, with the address of the letter it was opened from.
  const [addDraft, setAddDraft] = useState({ address: '', nth: 0 });
  const openAddDialog = useCallback((address = '') => {
    setAddDraft((prev) => ({ address, nth: prev.nth + 1 }));
    setAddDialogOpen(true);
  }, []);
  // Preserves the expanded 「加载更多」 row count in QuietBox across opening a letter and returning via Back.
  const [quietShownLimit, setQuietShownLimit] = useState(20);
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

  // Return focus to the triggering row/door when navigating back (including phone system Back),
  // falling back to the section title when that row is no longer present.
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listTriggerSelectorRef = useRef<string | null>(null);
  const quietTriggerSelectorRef = useRef<string | null>(null);
  const prevNavRef = useRef<{ detailOpen: boolean; kind: FriendsDetailSelection['kind'] | null }>({
    detailOpen,
    kind: activeFriendsDetail?.kind ?? null,
  });

  useEffect(() => {
    const prev = prevNavRef.current;
    const nextKind = activeFriendsDetail?.kind ?? null;
    prevNavRef.current = { detailOpen, kind: nextKind };

    let selector: string | null = null;
    let fallback: string | null = null;
    if (prev.kind === 'letter' && nextKind === 'quiet') {
      selector = quietTriggerSelectorRef.current;
      fallback = '[data-quiet-title]';
    } else if (prev.detailOpen && !detailOpen) {
      selector = listTriggerSelectorRef.current;
      fallback = '[data-contacts-title]';
    }
    if (!fallback) return;
    const targetFallback = fallback;
    const frame = requestAnimationFrame(() =>
      focusBySelectorOrFallback(rootRef.current, selector, targetFallback),
    );
    return () => cancelAnimationFrame(frame);
  }, [detailOpen, activeFriendsDetail]);

  // Manage phone scroll: detail opens at top (0), Back restores the list/quiet-box previous position.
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
    const saved = savedPhoneListScrollByKey.get(location.key);
    if (saved !== undefined) {
      savedPhoneListScrollByKey.delete(location.key);
      writeAppShellScrollTop(owner, saved);
      const frame = requestAnimationFrame(() => writeAppShellScrollTop(owner, saved));
      return () => cancelAnimationFrame(frame);
    }
    if (detailOpen) {
      writeAppShellScrollTop(owner, 0);
      const frame = requestAnimationFrame(() => writeAppShellScrollTop(owner, 0));
      return () => cancelAnimationFrame(frame);
    }
    return undefined;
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
      onMailboxesUpdated: () => {
        if (effectiveHandleRef.current) {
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
      if (!detailOpen) {
        listTriggerSelectorRef.current = `[data-contact-handle="${handle}"]`;
        if (!isDesktop) savePhoneScroll();
      }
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
    (selection: FriendsDetailSelection, triggerSelector?: string) => {
      const targetPath = friendsDetailPath(selection);
      const currentPath = `${location.pathname}${location.search}`;
      if (targetPath === currentPath) return;
      if (!detailOpen) {
        listTriggerSelectorRef.current = triggerSelector ?? null;
        if (!isDesktop) savePhoneScroll();
      }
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
      openFriendsDetail({ kind: row.kind, id: row.id }, `[data-contact-handle="${row.kind}:${row.id}"]`);
    },
    [openFriendsDetail],
  );

  const handleSelectBlocked = useCallback(
    (id: string) => {
      openFriendsDetail({ kind: 'blocked', id }, `[data-contact-handle="blocked:${id}"]`);
    },
    [openFriendsDetail],
  );

  const handleOpenQuietLetter = useCallback(
    (sender: QuietSender, box: QuietBoxKind) => {
      quietTriggerSelectorRef.current = `[data-quiet-open-sender="${sender.id}"]`;
      if (!isDesktop) savePhoneScroll();
      openFriendsDetail({ kind: 'letter', box, id: sender.newest, senderId: sender.id });
    },
    [isDesktop, openFriendsDetail, savePhoneScroll],
  );

  const handleOpenKnown = useCallback(
    (target: { kind: FriendKnownKind; id: string }) => {
      if (target.kind === 'request') {
        openFriendsDetail({ kind: 'requests' }, '[data-contacts-door="requests"]');
      } else {
        openFriendsDetail(
          { kind: target.kind, id: target.id },
          `[data-contact-handle="${target.kind}:${target.id}"]`,
        );
      }
    },
    [openFriendsDetail],
  );

  const handleBackToList = useCallback(() => {
    if (currentListDepth > 0) {
      navigate(-currentListDepth);
      return;
    }
    navigate('/contacts', { replace: true });
  }, [currentListDepth, navigate]);

  const letterBox = activeFriendsDetail?.kind === 'letter' ? activeFriendsDetail.box : 'quiet';
  const handleBackFromLetter = useCallback(() => {
    if (currentListDepth > 1) {
      navigate(-1);
      return;
    }
    navigate(`/contacts?view=${letterBox}`, {
      replace: true,
      ...(currentListDepth > 0 ? { state: { contactsListDepth: currentListDepth } } : {}),
    });
  }, [currentListDepth, letterBox, navigate]);

  const resolveBotName = useCallback(
    (handle: string): string => {
      const found = botForHandle(handle);
      return found ? displayName(found) : '';
    },
    [botForHandle, displayName],
  );

  // ----- Build pure view models -----
  const rosterUnavailable = canReadBots && botsLoaded && !botsListed;
  const listError = rosterUnavailable ? t('contacts.list.loadFailed') : null;

  const partnerRows = useMemo(
    () =>
      buildPartnerListRows(bots, t, now, {
        includeRole: canManage,
        rosterReadOrder,
        cardsByHandle,
      }),
    [bots, t, now, canManage, rosterReadOrder, cardsByHandle],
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

  // Scene `book` #11: show 「垃圾箱」 when any partner has an open mailbox OR quiet letters exist.
  // Never show 「没有」 when the quiet count is unknown or failed to read.
  const showQuietRow =
    lettersEnabled &&
    ((quietState.loaded && quietState.available && quietState.count > 0) ||
      (openMailboxState.loaded && openMailboxState.available && openMailboxState.hasOpen));

  const boxRow = (box: QuietBoxKind, state: typeof quietState) => ({
    loading: state.loading && !state.loaded,
    value:
      state.loaded && state.available ? (state.count > 0 ? String(state.count) : t('contacts.none')) : undefined,
    selected:
      isDesktop &&
      (activeFriendsDetail?.kind === 'quiet' || activeFriendsDetail?.kind === 'letter') &&
      activeFriendsDetail.box === box,
    onOpen: () => openFriendsDetail({ kind: 'quiet', box, senderId: null }, `[data-contacts-door="${box}"]`),
  });
  const quietRow = showQuietRow ? boxRow('quiet', quietState) : null;
  // Where this Avibe takes no strangers' letters, its server says so and the row is not there.
  // Null until it has: nothing is claimed about who may write before that.
  const strangersWrite = strangersState.loaded ? lettersEnabled && strangersState.available : null;
  const strangersRow =
    strangersWrite &&
    (strangersState.count > 0 ||
      (openMailboxState.loaded && openMailboxState.available && openMailboxState.hasOpen))
      ? boxRow('strangers', strangersState)
      : null;

  const requestsRow =
    lettersEnabled && waitingRequestsCount !== null && waitingRequestsCount > 0
      ? {
          count: waitingRequestsCount,
          selected: isDesktop && activeFriendsDetail?.kind === 'requests',
          onOpen: () => openFriendsDetail({ kind: 'requests' }, '[data-contacts-door="requests"]'),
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
    <Button type="button" variant="secondary" size="xs" onClick={() => openAddDialog()}>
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
      canEditSettings: canManage,
      canReadRole: canManage,
      canReadWaits,
      canReadRunning,
      t,
      now,
    });
  }, [
    activePartner,
    activeCardEntry,
    rosterReadOrder,
    canManage,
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
      if (
        cur &&
        (cur.kind === 'friend' || cur.kind === 'sent' || cur.kind === 'blocked') &&
        cur.id === id
      ) {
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
      const target = friendsState.blocked.find((b) => b.id === id);
      const res = await friendsState.unblockFriend(id);
      // A blocked stranger is forgotten on unblock -> close its card; a blocked friend returns
      // to `friends` under the same id so the open card transitions back to `FriendCardView`.
      if (res.ok && target?.was !== 'friend') clearDetailIfMatching(id);
      return res;
    },
    [clearDetailIfMatching, friendsState],
  );

  const friendsFirstLoadPending = friendsState.loading && !friendsState.loaded;
  const friendsUnreadError = !friendsState.loaded && friendsState.loadError;

  // An entry keeps ONE id across its whole friendship (`sent` <-> `friends` <-> `blocked`), so an open
  // card follows the id seamlessly when a waiting request becomes a friend, a friend is blocked, or a
  // blocked friend is unblocked.
  let resolvedOutsideKind: 'friend' | 'sent' | 'blocked' | null = null;
  let detail = null;
  if (effectiveHandle) {
    let emailSlot = null;
    if (activePartner && !activeCardNotFound) {
      if (lettersEnabled) {
        // Owner keeps reading `/api/mail/mailboxes` and ignores `card.addresses`.
        emailSlot = (
          <PartnerMailbox
            bot={activePartner.handle}
            partnerName={partnerCardModel?.displayName}
            onNavigate={handleNavigate}
          />
        );
      } else if (!isOwner && activeCardEntry?.card.addresses?.length) {
        // Managers and viewers see and copy open addresses from `card.addresses`, nothing else.
        emailSlot = <PartnerAddressesReadOnly addresses={activeCardEntry.card.addresses} />;
      }
    }
    detail = (
      <PartnerCardView
        model={activeCardNotFound ? null : partnerCardModel}
        loading={activeCardLoading || (!botsLoaded && !activePartner)}
        notFound={activeCardNotFound || (botsListed && !activePartner)}
        error={activePartner ? activeCardError : listError ?? activeCardError}
        onBack={!isDesktop && detailOpen ? handleBackToList : undefined}
        onNavigate={handleNavigate}
        emailSlot={emailSlot}
        renderWaitRow={(wait) => <CardWaitRow wait={wait} />}
        dealings={partnerDealings}
        onSelectDealingFriend={(friendId) =>
          openFriendsDetail({ kind: 'exchanged', id: friendId, bot: effectiveHandle, at: null })
        }
      />
    );
  } else if (activeFriendsDetail?.kind === 'requests') {
    detail = (
      <FriendRequestsView
        requests={friendsState.requests}
        proposals={friendsState.proposals}
        cannotCheck={friendsState.cannotCheck}
        strangersWrite={strangersWrite}
        loaded={friendsState.loaded}
        loading={friendsFirstLoadPending}
        error={friendsState.loadError ? t('contacts.mailFriends.requests.loadFailed') : null}
        now={now}
        resolveBotName={resolveBotName}
        isPending={friendsState.isPending}
        onAgreeRequest={(id) => friendsState.answerRequest({ id, answer: 'agree' })}
        onBlockRequest={(id) => friendsState.answerRequest({ id, answer: 'block' })}
        onAnswerProposal={(input) => friendsState.answerProposal(input)}
        onBack={!isDesktop ? handleBackToList : undefined}
      />
    );
  } else if (activeFriendsDetail?.kind === 'quiet') {
    const { box } = activeFriendsDetail;
    const boxState = box === 'quiet' ? quietState : strangersState;
    detail = (
      <QuietBoxView
        key={box}
        box={box}
        senders={boxState.senders}
        filterSenderId={activeFriendsDetail.senderId}
        shownLimit={quietShownLimit}
        onShowMore={() => setQuietShownLimit((prev) => prev + 20)}
        unavailableReason={boxState.loaded && !boxState.available ? boxState.reason : null}
        loaded={boxState.loaded}
        loading={boxState.loading && !boxState.loaded}
        error={
          boxState.loadError
            ? t(box === 'quiet' ? 'contacts.mailFriends.quiet.loadFailed' : 'contacts.mailFriends.strangers.loadFailed')
            : null
        }
        refreshError={boxState.refreshError}
        now={now}
        resolveBotName={resolveBotName}
        isUnblocking={friendsState.isPending}
        onSelectLetter={(sender) => handleOpenQuietLetter(sender, box)}
        onUnblockSender={(senderId) => friendsState.unblockFriend(senderId)}
        onAddFriend={openAddDialog}
        onAddPerson={friendsState.addPerson && ((address) => friendsState.addPerson!({ address }))}
        onNotJunk={box === 'quiet' ? quietState.handOverAll : undefined}
        onClearFilter={() =>
          navigate(`/contacts?view=${box}`, {
            replace: true,
            ...(currentListDepth > 0 ? { state: { contactsListDepth: currentListDepth } } : {}),
          })
        }
        onRetry={() => void boxState.refresh()}
        onBack={!isDesktop ? handleBackToList : undefined}
      />
    );
  } else if (activeFriendsDetail?.kind === 'letter') {
    const { box, senderId: letterSenderId } = activeFriendsDetail;
    detail = (
      <QuietLetterView
        key={`${box}:${activeFriendsDetail.id}`}
        box={box}
        letterId={activeFriendsDetail.id}
        redirectToListOnGone={activeFriendsDetail.fromOlder === true}
        now={now}
        botsListed={botsListed}
        isPartnerActive={(handle) => Boolean(botForHandle(handle))}
        resolveBotName={resolveBotName}
        onLoadLetter={box === 'quiet' ? quietState.getLetter : strangersState.getLetter}
        onHandOver={box === 'quiet' ? quietState.handOver : undefined}
        onAddFriend={openAddDialog}
        onAddPerson={friendsState.addPerson && ((address) => friendsState.addPerson!({ address }))}
        onBlockStranger={friendsState.blockFriend}
        onOpenOlderLetter={(olderId) => {
          // Replace in-place keeping the same list depth so `< 垃圾箱` and phone Back
          // still return directly to the quiet list.
          navigate(
            friendsDetailPath({
              kind: 'letter',
              box,
              id: olderId,
              senderId: letterSenderId,
              fromOlder: true,
            }),
            {
              replace: true,
              ...(currentListDepth > 0 ? { state: { contactsListDepth: currentListDepth } } : {}),
            },
          );
        }}
        onOpenSender={(address) => {
          const matchedBlocked =
            (letterSenderId ? friendsState.blocked.find((b) => b.id === letterSenderId) : null) ??
            friendsState.blocked.find((b) => b.address === address) ??
            null;
          if (matchedBlocked) {
            openFriendsDetail({ kind: 'blocked', id: matchedBlocked.id });
          } else {
            const matchedFriend =
              (letterSenderId ? friendsState.friends.find((f) => f.id === letterSenderId) : null) ??
              friendsState.friends.find((f) => f.address === address) ??
              null;
            if (matchedFriend) {
              openFriendsDetail({ kind: 'friend', id: matchedFriend.id });
            }
          }
        }}
        onOpenQuietBox={handleBackFromLetter}
        onBack={handleBackFromLetter}
      />
    );
  } else if (activeFriendsDetail?.kind === 'exchanged') {
    const { id, bot, at } = activeFriendsDetail;
    const listState = currentListDepth > 0 ? { state: { contactsListDepth: currentListDepth } } : {};
    detail = (
      <ExchangedLetterView
        key={`${id}:${bot}:${at ?? ''}`}
        friendId={id}
        bot={bot}
        at={at}
        now={now}
        resolveBotName={resolveBotName}
        onOpenFriend={() => openFriendsDetail({ kind: 'friend', id })}
        onOpenPartner={botForHandle(bot) ? () => handleSelectPartner(bot) : undefined}
        // In place, so that Back leaves the letters, not one letter after the other.
        onOpenOlder={(older) =>
          navigate(friendsDetailPath({ kind: 'exchanged', id, bot, at: older }), { replace: true, ...listState })
        }
        onBack={() => {
          if (currentListDepth > 1) navigate(-1);
          else navigate(friendsDetailPath({ kind: 'friend', id }), { replace: true, ...listState });
        }}
      />
    );
  } else if (
    activeFriendsDetail?.kind === 'friend' ||
    activeFriendsDetail?.kind === 'sent' ||
    activeFriendsDetail?.kind === 'blocked'
  ) {
    const targetId = activeFriendsDetail.id;
    const friendMatch = friendsState.friends.find((item) => item.id === targetId) ?? null;
    const sentMatch =
      friendsState.sent.find((item) => item.id === targetId) ??
      (!friendsState.loaded ? recentlyCreatedSent[targetId] ?? null : null);
    const blockedMatch = friendsState.blocked.find((item) => item.id === targetId) ?? null;

    let effectiveKind: 'friend' | 'sent' | 'blocked' = activeFriendsDetail.kind;
    if (effectiveKind === 'friend' && !friendMatch) {
      if (blockedMatch) effectiveKind = 'blocked';
      else if (sentMatch) effectiveKind = 'sent';
    } else if (effectiveKind === 'sent' && !sentMatch) {
      if (friendMatch) effectiveKind = 'friend';
      else if (blockedMatch) effectiveKind = 'blocked';
    } else if (effectiveKind === 'blocked' && !blockedMatch) {
      if (friendMatch) effectiveKind = 'friend';
      else if (sentMatch) effectiveKind = 'sent';
    }

    resolvedOutsideKind = effectiveKind;
    if (effectiveKind === 'friend') {
      detail = (
        <FriendCardView
          key={targetId}
          friend={friendMatch}
          pending={friendsState.isPending(targetId)}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          now={now}
          resolveBotName={resolveBotName}
          botForHandle={botForHandle}
          onOpenLetters={(bot) => openFriendsDetail({ kind: 'exchanged', id: targetId, bot, at: null })}
          onEditFriend={friendsState.editFriend}
          onRemoveFriend={handleRemoveFriend}
          onBlockFriend={friendsState.blockFriend}
          onBack={!isDesktop ? handleBackToList : undefined}
        />
      );
    } else if (effectiveKind === 'sent') {
      detail = (
        <SentRequestCardView
          key={targetId}
          sent={sentMatch}
          pending={friendsState.isPending(targetId)}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          strangersWrite={strangersWrite}
          now={now}
          resolveBotName={resolveBotName}
          onWithdraw={handleWithdrawSent}
          onSendAgain={(input) => friendsState.againSent(input)}
          onBack={!isDesktop ? handleBackToList : undefined}
        />
      );
    } else {
      const liveQuietSender =
        quietState.loaded && quietState.available && !quietState.loadError
          ? quietState.senders.find((s) => s.id === targetId)
          : undefined;
      detail = (
        <BlockedCardView
          key={targetId}
          entry={blockedMatch}
          quietCount={
            quietState.loaded && quietState.available && !quietState.loadError
              ? liveQuietSender
                ? liveQuietSender.letters
                : 0
              : undefined
          }
          pending={friendsState.isPending(targetId)}
          restoring={friendsState.isRestoringBlocked(targetId)}
          refreshError={friendsState.refreshError}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          now={now}
          onOpenQuietBox={(senderId) => openFriendsDetail({ kind: 'quiet', box: 'quiet', senderId })}
          onUnblock={handleUnblockFriend}
          onRetryRefresh={() => void friendsState.refresh()}
          onBack={!isDesktop ? handleBackToList : undefined}
        />
      );
    }
  }

  const selectedOutsideKey =
    isDesktop &&
    activeFriendsDetail &&
    (activeFriendsDetail.kind === 'friend' ||
      activeFriendsDetail.kind === 'sent' ||
      activeFriendsDetail.kind === 'blocked') &&
    resolvedOutsideKind
      ? `${resolvedOutsideKind}:${activeFriendsDetail.id}`
      : isDesktop && activeFriendsDetail?.kind === 'exchanged'
        ? `friend:${activeFriendsDetail.id}`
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
        strangersRow={strangersRow}
        quietRow={quietRow}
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
          key={addDraft.nth}
          open={addDialogOpen}
          initialAddress={addDraft.address}
          onOpenChange={setAddDialogOpen}
          submitting={friendsState.adding}
          onFindFriend={friendsState.findFriend}
          onAddFriend={friendsState.addFriend}
          onAddPerson={friendsState.addPerson}
          onAddedPerson={(entry) => openFriendsDetail({ kind: 'friend', id: entry.id })}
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
