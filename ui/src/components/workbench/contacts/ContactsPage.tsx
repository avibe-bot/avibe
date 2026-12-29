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

import { AVIBE_BOT_APP_URL } from '@/components/devices/paths';
import { Button } from '@/components/ui/button';
import { ApiError, useApi } from '@/context/ApiContext';
import { useWorkbenchInbox } from '@/context/WorkbenchInboxContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { HarnessWaitsCounts } from '@/lib/apiClient/types';
import { botSessionPath, nextBotActivityReadOrder } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '@/lib/mobileProjectsListMemory';
import { isSettingsEntryPath, settingsOverlayContinuationState } from '@/lib/settingsOverlay';
import { usePartnerTopics } from '@/lib/topicList/usePartnerTopics';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useMinute } from '@/lib/useMinute';

import { CapabilityTabs } from '../CapabilityTabs';
import type { FriendKnownKind, LetterSentRequest, OwnAnswer } from '../letters/friendsApi';
import { hangLetter } from '../letters/hangLetter';
import type { ListedLetter } from '../letters/lettersListApi';
import { PartnerMailbox } from '../letters/PartnerMailbox';
import { useFriends, type FriendsActionResult } from '../letters/useFriends';
import { useFriendsCount } from '../letters/useFriendsCount';
import { useHasOpenMailbox, useQuietMail } from '../letters/useQuietMail';
import { WORKSPACE_NOTICE_SESSION_ID } from '../sessionArchived';
import { newTopicPath } from '../topics/newTopicPath';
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
import { ContactsMail } from './ContactsMail';
import { ContactsPageView } from './ContactsPageView';
import { FriendCardView } from './FriendCardView';
import { FriendRequestsView } from './FriendRequestsView';
import {
  buildBlockedRows,
  buildFriendAndSentRows,
  buildOwnRows,
  buildPartnerDealings,
  ownKey,
  ownPartnerAsFriend,
  readOwnKey,
  resolveContactsHeaderState,
  type FriendListRowModel,
  type OwnListRowModel,
} from './friendsModel';
import { mailPath, readMailSelection, type MailSelection } from './mailRoute';
import { PartnerAddressesReadOnly } from './PartnerAddressesReadOnly';
import { PartnerCardView } from './PartnerCardView';
import { CardWaitRow } from '../waits/CardWaitRow';
import { SentRequestCardView } from './SentRequestCardView';

type FriendsDetailSelection =
  /** `id`: the one a notice leads to; `msg`: that notice, which has been read by it. */
  | { kind: 'requests'; id?: string | null; msg?: string | null }
  | { kind: 'mail'; mail: MailSelection }
  /** `name`: of 「我的实例」, which partner of that Avibe. */
  | { kind: 'friend'; id: string; name?: string | null }
  | { kind: 'sent'; id: string }
  | { kind: 'blocked'; id: string };

function readFriendsDetailFromSearch(search: string): FriendsDetailSelection | null {
  const params = new URLSearchParams(search);
  if (params.get('view') === 'requests') return { kind: 'requests', id: params.get('request'), msg: params.get('msg') };
  const mail = readMailSelection(params);
  if (mail) return { kind: 'mail', mail };
  const friendId = params.get('friend');
  if (friendId) return { kind: 'friend', id: friendId, name: params.get('name') || null };
  const sentId = params.get('sent');
  if (sentId) return { kind: 'sent', id: sentId };
  const blockedId = params.get('blocked');
  if (blockedId) return { kind: 'blocked', id: blockedId };
  return null;
}

function readDepth(state: unknown, key: 'contactsListDepth' | 'mailDepth'): number {
  if (!state || typeof state !== 'object') return 0;
  const raw = state as Record<string, unknown>;
  const depth = raw[key];
  if (typeof depth === 'number' && Number.isInteger(depth) && depth > 0) return depth;
  return key === 'contactsListDepth' && raw.fromContactsList === true ? 1 : 0;
}

function friendsDetailPath(selection: FriendsDetailSelection): string {
  if (selection.kind === 'requests') return '/contacts?view=requests';
  if (selection.kind === 'mail') return mailPath(selection.mail);
  const name = selection.kind === 'friend' && selection.name ? `&name=${encodeURIComponent(selection.name)}` : '';
  return `/contacts?${selection.kind}=${encodeURIComponent(selection.id)}${name}`;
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

/** The push has led here, past the Inbox: what it said has been read by that. Only where nothing else of the same place is unread, for a read
 *  goes up to a message and would take an earlier notice with it. */
function NoticeRead({ messageId }: { messageId: string }) {
  const { unreadBySession, unreadLoaded, markRead } = useWorkbenchInbox({ feed: false });
  const done = useRef(false);
  const only = unreadLoaded === true && unreadBySession[WORKSPACE_NOTICE_SESSION_ID] === 1;
  useEffect(() => {
    if (!only || done.current) return;
    done.current = true;
    void markRead(WORKSPACE_NOTICE_SESSION_ID, messageId);
  }, [only, markRead, messageId]);
  return null;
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

  const topicsEnabled = useTopicListEnabled();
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
  // Holds just-created sent entries so opening one while the big list read is still unread
  // displays the real entry instead of claiming it is gone.
  const [recentlyCreatedSent, setRecentlyCreatedSent] = useState<Record<string, LetterSentRequest>>({});

  // Friends of whose Avibe he just said 「不是我的」, and on which page: there it is said that they stay friends.
  const [kept, setKept] = useState<readonly { id: string; avibe: string; on: string }[]>([]);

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
  const letterTriggerSelectorRef = useRef<string | null>(null);
  const letterOpen = activeFriendsDetail?.kind === 'mail' && activeFriendsDetail.mail.open !== null;
  const prevNavRef = useRef({ detailOpen, letterOpen });

  useEffect(() => {
    const prev = prevNavRef.current;
    prevNavRef.current = { detailOpen, letterOpen };

    let selector: string | null = null;
    let fallback: string | null = null;
    if (prev.letterOpen && !letterOpen && activeFriendsDetail?.kind === 'mail') {
      selector = letterTriggerSelectorRef.current;
      fallback = '[data-mail-tab][aria-selected="true"], [data-mail-narrowed]';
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
  }, [detailOpen, letterOpen, activeFriendsDetail]);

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
  const waitsReqRef = useRef(0);

  const fetchWaitsCounts = useCallback(async () => {
    if (!canReadWaits || isPageHidden()) return;
    const req = ++waitsReqRef.current;
    try {
      const result = await api.getHarnessWaitsCounts({ cache: false, handleError: false });
      if (req !== waitsReqRef.current) return;
      if (result.ok) setWaitsCounts(result.counts);
    } catch {
      // Keep the last known number in the row.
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

  const currentListDepth = readDepth(location.state, 'contactsListDepth');
  const mailDepth = readDepth(location.state, 'mailDepth');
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

  const talkAboutLetter = useCallback(
    (handle: string, id: string, row?: ListedLetter) => {
      const partner = botForHandle(handle);
      if (partner) void hangLetter(api, partner.session_id, id, row).then(() => navigate(`${botSessionPath(partner)}?view=chat`));
    },
    [api, botForHandle, navigate],
  );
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
    (selection: FriendsDetailSelection, triggerSelector?: string, more?: object) => {
      const targetPath = friendsDetailPath(selection);
      const currentPath = `${location.pathname}${location.search}`;
      if (targetPath === currentPath) return;
      if (!detailOpen) {
        listTriggerSelectorRef.current = triggerSelector ?? null;
        if (!isDesktop) savePhoneScroll();
      }
      const state = nextCardHistoryState();
      navigate(targetPath, state || more ? { state: { ...state, ...more } } : undefined);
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

  const handleSelectOwn = useCallback(
    (row: OwnListRowModel) => openFriendsDetail({ kind: 'friend', ...readOwnKey(row.key) }, `[data-contact-handle="${row.key}"]`),
    [openFriendsDetail],
  );

  const handleSelectBlocked = useCallback(
    (id: string) => {
      openFriendsDetail({ kind: 'blocked', id }, `[data-contact-handle="blocked:${id}"]`);
    },
    [openFriendsDetail],
  );

  const openMail = useCallback(
    (mail: Partial<MailSelection>, triggerSelector?: string, more?: object) =>
      openFriendsDetail({ kind: 'mail', mail: { tab: 'all', card: null, bot: null, open: null, ...mail } }, triggerSelector, more),
    [openFriendsDetail],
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

  const activeMail = activeFriendsDetail?.kind === 'mail' ? activeFriendsDetail.mail : null;
  const goInMail = useCallback(
    (mail: MailSelection, { replace = false, from }: { replace?: boolean; from?: string } = {}) => {
      if (from) letterTriggerSelectorRef.current = from;
      // Beside the list there is one step for the open letter, whichever it is: Back never walks through all he read.
      // Another list is another step.
      const sameList = (['tab', 'card', 'name', 'bot', 'like'] as const).every((key) => (activeMail?.[key] ?? null) === (mail[key] ?? null));
      if (replace || (isDesktop && mailDepth > 0 && sameList)) {
        navigate(mailPath(mail), { replace: true, state: location.state });
        return;
      }
      if (!isDesktop) savePhoneScroll();
      navigate(mailPath(mail), {
        state: {
          ...(location.state as object | null),
          ...(currentListDepth > 0 ? { contactsListDepth: currentListDepth + 1 } : {}),
          mailDepth: mailDepth + 1,
        },
      });
    },
    [activeMail, currentListDepth, isDesktop, location.state, mailDepth, navigate, savePhoneScroll],
  );
  const closeLetter = useCallback(() => {
    if (!activeMail) return;
    if (!isDesktop && mailDepth > 0) navigate(-1);
    else goInMail({ ...activeMail, open: null }, { replace: true });
  }, [activeMail, goInMail, isDesktop, mailDepth, navigate]);
  // Where 「邮件」 was opened: the card it is narrowed to, of the two the one he came from; else the contacts.
  const cameFromPartner = (location.state as { fromPartner?: boolean } | null)?.fromPartner === true;
  const mailHome = !activeMail || (!activeMail.card && !activeMail.bot) ? null : activeMail.bot && (cameFromPartner || !activeMail.card) ? 'partner' : 'card';
  const leaveMail = useCallback(() => {
    if (!mailHome) handleBackToList();
    else if (currentListDepth > mailDepth) navigate(-(mailDepth + 1));
    else if (mailHome === 'card') navigate(friendsDetailPath({ kind: 'friend', id: activeMail!.card!, name: activeMail!.name }), { replace: true });
    else navigate(contactCardPath(activeMail!.bot!), { replace: true });
  }, [activeMail, currentListDepth, handleBackToList, mailDepth, mailHome, navigate]);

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

  const ownRows = useMemo(
    () => (lettersEnabled && friendsState.available ? buildOwnRows(friendsState.own, t, now, resolveBotName) : []),
    [lettersEnabled, friendsState.available, friendsState.own, t, now, resolveBotName],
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
        return friendsState.requests.length + friendsState.proposals.length + friendsState.ownAsks.length;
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
    friendsState.ownAsks.length,
    friendsCountState.loaded,
    friendsCountState.available,
    friendsCountState.reason,
    friendsCountState.waiting,
  ]);

  const activeWaitsCounts = canReadWaits ? waitsCounts : null;
  const activeWaitsLoading = canReadWaits && !waitsSettled && waitsCounts === null;

  const headerState = useMemo(
    () =>
      resolveContactsHeaderState(waitingRequestsCount, lettersEnabled, t, friendsState.ownAsks.length > 0),
    [lettersEnabled, waitingRequestsCount, t, friendsState.ownAsks.length],
  );

  const waitsRow = useMemo(
    () => resolveWaitsRowSummary(activeWaitsCounts, canReadWaits, t, { loading: activeWaitsLoading }),
    [activeWaitsCounts, canReadWaits, t, activeWaitsLoading],
  );

  // Where this Avibe takes no strangers' letters, its server says so.
  // Null until it has: nothing is claimed about who may write before that.
  const strangersWrite = strangersState.loaded ? lettersEnabled && strangersState.available : null;
  // 「邮件」 is there once any partner has an open mailbox, or a letter lies in one of the two boxes.
  const mailShown =
    lettersEnabled &&
    ((openMailboxState.loaded && openMailboxState.available && openMailboxState.hasOpen) || quietState.count > 0 || strangersState.count > 0);
  const mailRow = mailShown ? { onOpen: () => openMail({}, '[data-contacts-door="mail"]') } : null;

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

  const partnerTopics = usePartnerTopics(
    canReadBots && !activeCardNotFound ? effectiveHandle : null,
  );

  const partnerDealings = useMemo(
    () =>
      lettersEnabled && friendsState.available && activePartner
        ? buildPartnerDealings(activePartner.handle, friendsState.friends, t, now, friendsState.own)
        : [],
    [lettersEnabled, friendsState.available, activePartner, friendsState.friends, friendsState.own, t, now],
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

  /** 「是我的 / 不是我的」, wherever he is asked. The answer says what became of it. */
  const handleAnswerOwn = useCallback(
    async (id: string, answer: OwnAnswer) => {
      const res = await friendsState.answerOwn({ id, answer });
      const on = activeFriendsDetailRef.current;
      if (!res.ok || !mountedRef.current || !on || on.kind === 'mail') return res;
      if (res.data.kind === 'friend') {
        const { id: friendId, avibe } = res.data.entry;
        setKept((prev) => [...prev.filter((item) => item.id !== friendId), { id: friendId, avibe, on: on.kind }]);
      } else if (on.kind === 'requests' || on.id === id) {
        // Its card says what followed and what an Avibe in his account that is not his may mean.
        if (res.data.kind === 'blocked') {
          const depth = currentListDepthRef.current;
          navigate(friendsDetailPath({ kind: 'blocked', id: res.data.entry.id }), {
            replace: true,
            ...(depth > 0 ? { state: { contactsListDepth: depth } } : {}),
          });
        } else clearDetailIfMatching(id);
      }
      return res;
    },
    [clearDetailIfMatching, friendsState, navigate],
  );
  const answerOwnCard = async (id: string, answer: OwnAnswer): Promise<FriendsActionResult<void>> => {
    const res = await handleAnswerOwn(id, answer);
    return res.ok ? { ok: true } : res;
  };

  const friendsFirstLoadPending = friendsState.loading && !friendsState.loaded;
  const friendsUnreadError = !friendsState.loaded && friendsState.loadError;

  // An entry keeps ONE id across its whole friendship (`sent` <-> `friends` <-> `blocked`), so an open
  // card follows the id seamlessly when a waiting request becomes a friend, a friend is blocked, or a
  // blocked friend is unblocked.
  let outsideKey: string | null = null;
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
        onOpenAllLetters={
          mailShown && (partnerDealings.length > 0 || activeCardEntry?.card.addresses?.length)
            ? () => openMail({ bot: effectiveHandle }, undefined, { fromPartner: true })
            : undefined
        }
        newTopicHref={topicsEnabled && capabilities.can_chat ? newTopicPath({ partner: effectiveHandle, projectId: null }) : null}
        topics={partnerTopics}
        onSelectDealingFriend={(key) => {
          const { id, name } = readOwnKey(key);
          openMail({ card: id, name, bot: effectiveHandle }, undefined, { fromPartner: true });
        }}
      />
    );
  } else if (activeFriendsDetail?.kind === 'requests') {
    detail = (
      <>
      {activeFriendsDetail.msg ? <NoticeRead key={activeFriendsDetail.msg} messageId={activeFriendsDetail.msg} /> : null}
      <FriendRequestsView
        focusId={activeFriendsDetail.id}
        ownAsks={friendsState.ownAsks}
        onAnswerOwn={handleAnswerOwn}
        keptAsFriends={kept.filter((item) => item.on === 'requests').map(({ id, avibe }) => ({ id, avibe, accountHref: AVIBE_BOT_APP_URL }))}
        requests={friendsState.requests}
        friends={friendsState.friends}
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
      </>
    );
  } else if (
    activeFriendsDetail?.kind === 'friend' ||
    activeFriendsDetail?.kind === 'sent' ||
    activeFriendsDetail?.kind === 'blocked'
  ) {
    const targetId = activeFriendsDetail.id;
    const ownMatch = friendsState.own.find((item) => item.id === targetId);
    const ownName = activeFriendsDetail.kind === 'friend' ? activeFriendsDetail.name ?? null : null;
    const friendMatch = ownMatch ? ownPartnerAsFriend(ownMatch, ownName) : friendsState.friends.find((item) => item.id === targetId) ?? null;
    const partnerName = ownMatch ? ownMatch.names.find((item) => item.name === ownName)?.name ?? ownMatch.names[0]?.name ?? null : null;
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

    outsideKey = ownMatch && effectiveKind === 'friend' ? ownKey(targetId, partnerName ?? '') : `${effectiveKind}:${targetId}`;
    if (effectiveKind === 'friend') {
      detail = (
        <FriendCardView
          key={ownMatch ? outsideKey : targetId}
          friend={friendMatch}
          friends={friendsState.friends}
          own={
            ownMatch
              ? {
                  avibe: ownMatch.avibe,
                  friend: ownMatch.friend,
                  onNotMine: () => answerOwnCard(targetId, 'not_mine'),
                  onMine: () => answerOwnCard(targetId, 'mine'),
                }
              : null
          }
          keptAsFriend={kept.some((item) => item.id === targetId && item.on === 'friend') ? { accountHref: AVIBE_BOT_APP_URL } : null}
          pending={friendsState.isPending(targetId)}
          loading={friendsFirstLoadPending}
          unreadError={friendsUnreadError}
          now={now}
          resolveBotName={resolveBotName}
          botForHandle={botForHandle}
          onOpenLetters={(bot) => openMail({ card: targetId, name: partnerName, bot })}
          onOpenAllLetters={() => openMail({ card: targetId, name: partnerName })}
          onEditFriend={!ownMatch ? friendsState.editFriend : partnerName ? (input) => friendsState.editFriend({ ...input, partner: partnerName }) : undefined}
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
          onOpenQuietBox={(senderId) => openMail({ tab: 'junk', card: senderId })}
          wasOwn={blockedMatch?.was === 'own'}
          onMine={(id) => answerOwnCard(id, 'mine')}
          accountHref={AVIBE_BOT_APP_URL}
          onUnblock={handleUnblockFriend}
          onRetryRefresh={() => void friendsState.refresh()}
          onBack={!isDesktop ? handleBackToList : undefined}
        />
      );
    }
  }

  const selectedOutsideKey = isDesktop ? outsideKey : null;

  return (
    <div ref={rootRef}>
      {activeMail ? (
        <ContactsMail
          key={JSON.stringify([activeMail.tab, activeMail.card, activeMail.name, activeMail.bot, activeMail.like])}
          selection={activeMail}
          home={mailHome}
          now={now}
          isDesktop={isDesktop}
          botForHandle={botForHandle}
          botsListed={botsListed}
          resolveBotName={resolveBotName}
          friends={friendsState}
          junk={quietState}
          onGo={goInMail}
          onCloseLetter={closeLetter}
          onLeave={leaveMail}
          onAddFriend={openAddDialog}
          onTalk={talkAboutLetter}
        />
      ) : (
      <ContactsPageView
        topStrip={<CapabilityTabs />}
        headerState={headerState}
        headerActions={headerActions}
        requestsRow={requestsRow}
        partners={partnerRows}
        ownPartners={ownRows}
        onSelectOwn={handleSelectOwn}
        outsideFriends={outsideFriends}
        blocked={blockedRows}
        inviteHint={inviteHint}
        friendsLoadError={friendsListLoadError}
        partnersLoading={!botsLoaded}
        listError={listError}
        waitsRow={waitsRow}
        mailRow={mailRow}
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
      )}
      {lettersEnabled ? (
        <AddFriendDialog
          key={addDraft.nth}
          open={addDialogOpen}
          initialAddress={addDraft.address}
          onOpenChange={setAddDialogOpen}
          submitting={friendsState.adding}
          onFindFriend={friendsState.findFriend}
          onAddFriend={friendsState.addFriend}
          senders={friendsState.senders.map((item) => ({ ...item, name: resolveBotName(item.bot) }))}
          onAddPerson={friendsState.addPerson}
          onAddBeside={friendsState.addBeside}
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
