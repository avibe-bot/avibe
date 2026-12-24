// 通讯录 (Contacts) container: reads partners via `useBots()`, the active partner's card via
// `GET /api/bots/<handle>/card`, and global wait counts via `GET /api/harness/waits/counts`.
// Reconciles list row and card activity by newest request order, uses one 5 s gatherer for
// roster + card and one for waits counts (nothing while hidden), retries an unreadable roster
// once a minute while visible, holds list order while touched/hovered, and manages phone scroll.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate, useParams } from 'react-router-dom';

import { ApiError, useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { HarnessWaitsCounts } from '@/lib/apiClient/types';
import { nextBotActivityReadOrder } from '@/lib/bots';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '@/lib/mobileProjectsListMemory';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useMinute } from '@/lib/useMinute';

import { CapabilityTabs } from '../CapabilityTabs';
import {
  CONTACTS_ROSTER_RETRY_MS,
  buildPartnerListRows,
  contactCardPath,
  createGatheredRefresh,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
  selectNewerActivity,
  type GatheredRefresh,
  type TimedBotCard,
} from './contactsModel';
import { ContactsPageView } from './ContactsPageView';
import { PartnerCardView } from './PartnerCardView';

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

// Per-history-entry phone list scroll position so Back from a partner card restores the exact spot.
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
  const { capabilities } = useInstanceAuthorization();
  const {
    bots,
    loaded: botsLoaded,
    listed: botsListed,
    rosterReadOrder = 0,
    botForHandle,
    holdOrder,
    refresh: refreshBots,
  } = useBots();
  const minute = useMinute();
  const now = minute * 60_000;

  const canManageOwner = capabilities.is_instance_owner === true;
  const canReadBots = capabilities.can_read_instance === true || canManageOwner;
  const canReadWaits = capabilities.can_chat === true;
  const canReadRunning = capabilities.can_use_agents === true;

  const routeHandle = propHandle ?? params.handle ?? null;
  const detailOpen = routeHandle !== null;
  const effectiveHandle = routeHandle;

  // Hold the partners list order whenever a mouse pointer hovers or a finger touches it.
  const [pointerHeld, setPointerHeld] = useState(false);
  useEffect(() => (pointerHeld ? holdOrder() : undefined), [pointerHeld, holdOrder]);

  // Manage phone scroll: card opens at top (0), Back restores the list's previous position.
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
  const handleNavigate = useCallback((href: string) => {
    navigate(href);
  }, [navigate]);

  const handleSelectPartner = useCallback((handle: string) => {
    if (handle === effectiveHandle) {
      if (canReadBots && !isPageHidden()) {
        noteDirectCardRead();
        void fetchPartnerCard(handle);
      }
      return;
    }
    if (!isDesktop) savePhoneScroll();
    navigate(contactCardPath(handle), { state: { fromContactsList: true } });
  }, [canReadBots, effectiveHandle, fetchPartnerCard, isDesktop, navigate, noteDirectCardRead, savePhoneScroll]);

  const openedFromList = Boolean(
    location.state &&
      typeof location.state === 'object' &&
      (location.state as { fromContactsList?: unknown }).fromContactsList === true,
  );

  const handleBack = useCallback(() => {
    if (openedFromList) {
      navigate(-1);
      return;
    }
    navigate('/contacts');
  }, [navigate, openedFromList]);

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

  const activeWaitsCounts = canReadWaits ? waitsCounts : null;
  const activeWaitsStale = canReadWaits && waitsCountsStale;
  const activeWaitsLoading = canReadWaits && !waitsSettled && waitsCounts === null;

  const headerState = useMemo(
    () => resolveContactsHeaderState(activeWaitsCounts, canReadWaits, t, { stale: activeWaitsStale }),
    [activeWaitsCounts, canReadWaits, t, activeWaitsStale],
  );

  const waitsRow = useMemo(
    () => resolveWaitsRowSummary(activeWaitsCounts, canReadWaits, t, { loading: activeWaitsLoading }),
    [activeWaitsCounts, canReadWaits, t, activeWaitsLoading],
  );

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

  const detail = effectiveHandle ? (
    <PartnerCardView
      model={activeCardNotFound ? null : partnerCardModel}
      loading={activeCardLoading || (!botsLoaded && !activePartner)}
      notFound={activeCardNotFound || (botsListed && !activePartner)}
      error={activePartner ? activeCardError : listError ?? activeCardError}
      onBack={!isDesktop && detailOpen ? handleBack : undefined}
      onNavigate={handleNavigate}
    />
  ) : null;

  return (
    <div ref={rootRef}>
      <ContactsPageView
        topStrip={<CapabilityTabs />}
        headerState={headerState}
        partners={partnerRows}
        partnersLoading={!botsLoaded}
        listError={listError}
        waitsRow={waitsRow}
        selectedHandle={isDesktop ? effectiveHandle : null}
        detailOpen={detailOpen}
        detail={detail}
        onSelectPartner={handleSelectPartner}
        onNavigate={handleNavigate}
        onPartnersPointerHoldChange={setPointerHeld}
      />
    </div>
  );
}
