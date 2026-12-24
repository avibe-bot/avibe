// 通讯录 (Contacts) container: reads partners via `useBots()`, the active partner's card via
// `GET /api/bots/<handle>/card`, and global wait counts via `GET /api/harness/waits/counts`.
// Respects capabilities (never fetches or renders waits/running for unauthorized readers),
// gathers bursty events to at most one read every 5 s (nothing while hidden), keeps list order
// still while touched/hovered, and restores phone list scroll on Back.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate, useParams } from 'react-router-dom';

import { useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import type { BotCard, HarnessWaitsCounts } from '@/lib/apiClient/types';
import { APP_SHELL_SCROLL_ID, writeAppShellScrollTop } from '@/lib/mobileProjectsListMemory';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useMinute } from '@/lib/useMinute';

import { CapabilityTabs } from '../CapabilityTabs';
import {
  buildPartnerListRows,
  contactCardPath,
  createGatheredRefresh,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
  type GatheredRefresh,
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
  const { bots, loaded: botsLoaded, botForHandle, holdOrder, refresh: refreshBots } = useBots();
  const minute = useMinute();
  const now = useMemo(() => Date.now(), [minute]);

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

  // Preserve phone list scroll position when opening a partner card and returning via Back.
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
    if (isDesktop || detailOpen) return;
    const saved = savedPhoneListScrollByKey.get(location.key);
    if (saved === undefined) return;
    const owner = scrollOwner(rootRef.current);
    if (!owner) return;
    savedPhoneListScrollByKey.delete(location.key);
    writeAppShellScrollTop(owner, saved);
    const frame = requestAnimationFrame(() => writeAppShellScrollTop(owner, saved));
    return () => cancelAnimationFrame(frame);
  }, [isDesktop, detailOpen, location.key, bots.length]);

  const botsRef = useRef(bots);
  useEffect(() => {
    botsRef.current = bots;
  }, [bots]);

  const refreshBotsRef = useRef(refreshBots);
  useEffect(() => {
    refreshBotsRef.current = refreshBots;
  }, [refreshBots]);

  // ----- Waits counts (`GET /api/harness/waits/counts`) -----
  const [waitsCounts, setWaitsCounts] = useState<HarnessWaitsCounts | null>(null);
  const [waitsLoading, setWaitsLoading] = useState(false);
  const waitsCountsRef = useRef<HarnessWaitsCounts | null>(null);
  const waitsReqRef = useRef(0);
  useEffect(() => {
    waitsCountsRef.current = waitsCounts;
  }, [waitsCounts]);

  const fetchWaitsCounts = useCallback(async () => {
    if (!canReadWaits || isPageHidden()) return;
    const req = ++waitsReqRef.current;
    if (waitsCountsRef.current === null) setWaitsLoading(true);
    try {
      const result = await api.getHarnessWaitsCounts({ cache: false, handleError: false });
      if (req !== waitsReqRef.current) return;
      if (result.ok) {
        setWaitsCounts(result.counts);
      }
    } catch {
      // Keep the last known counts on transient failures (never replace with 0).
    } finally {
      if (req === waitsReqRef.current) setWaitsLoading(false);
    }
  }, [api, canReadWaits]);

  // ----- Active partner card (`GET /api/bots/<handle>/card`) -----
  const [cardsByHandle, setCardsByHandle] = useState<Record<string, BotCard>>({});
  const [cardLoadingHandle, setCardLoadingHandle] = useState<string | null>(null);
  const [cardErrorByHandle, setCardErrorByHandle] = useState<Record<string, string | null>>({});
  const cardReqRef = useRef(0);
  const cardsRef = useRef(cardsByHandle);
  useEffect(() => {
    cardsRef.current = cardsByHandle;
  }, [cardsByHandle]);

  const effectiveHandleRef = useRef(effectiveHandle);
  useEffect(() => {
    effectiveHandleRef.current = effectiveHandle;
  }, [effectiveHandle]);

  const fetchPartnerCard = useCallback(async (handle: string) => {
    if (!canReadBots || isPageHidden()) return;
    const req = ++cardReqRef.current;
    const hasCached = handle in cardsRef.current;
    if (!hasCached) setCardLoadingHandle(handle);
    try {
      const card = await api.getBotCard(handle, { cache: false, handleError: false });
      if (req !== cardReqRef.current) return;
      setCardsByHandle((prev) => ({ ...prev, [handle]: card }));
      setCardErrorByHandle((prev) => (prev[handle] ? { ...prev, [handle]: null } : prev));
    } catch {
      if (req !== cardReqRef.current) return;
      setCardErrorByHandle((prev) => ({ ...prev, [handle]: t('contacts.card.loadFailed') }));
    } finally {
      if (req === cardReqRef.current) {
        setCardLoadingHandle((prev) => (prev === handle ? null : prev));
      }
    }
  }, [api, canReadBots, t]);

  // ----- Gathered refreshers (at most one read per 5 s; nothing while hidden) -----
  const waitsGatherRef = useRef<GatheredRefresh | null>(null);
  const cardGatherRef = useRef<GatheredRefresh | null>(null);
  const rosterGatherRef = useRef<GatheredRefresh | null>(null);

  useEffect(() => {
    const waitsGather = createGatheredRefresh(() => {
      void fetchWaitsCounts();
    });
    const cardGather = createGatheredRefresh(() => {
      const handle = effectiveHandleRef.current;
      if (handle) void fetchPartnerCard(handle);
    });
    const rosterGather = createGatheredRefresh(() => {
      void refreshBotsRef.current?.();
    });
    waitsGatherRef.current = waitsGather;
    cardGatherRef.current = cardGather;
    rosterGatherRef.current = rosterGather;

    return () => {
      waitsGather.dispose();
      cardGather.dispose();
      rosterGather.dispose();
      waitsGatherRef.current = null;
      cardGatherRef.current = null;
      rosterGatherRef.current = null;
    };
  }, [fetchWaitsCounts, fetchPartnerCard]);

  // Initial read of waits counts on open (deferred if page starts hidden).
  useEffect(() => {
    if (!canReadWaits) {
      waitsReqRef.current += 1;
      setWaitsCounts(null);
      setWaitsLoading(false);
      return;
    }
    if (isPageHidden()) {
      waitsGatherRef.current?.request();
      return;
    }
    waitsGatherRef.current?.noteDirectRun();
    void fetchWaitsCounts();
  }, [canReadWaits, fetchWaitsCounts]);

  // Initial read of active partner card when opened or switched.
  useEffect(() => {
    if (!effectiveHandle || !canReadBots) {
      cardReqRef.current += 1;
      setCardLoadingHandle(null);
      return;
    }
    if (isPageHidden()) {
      cardGatherRef.current?.request();
      return;
    }
    cardGatherRef.current?.noteDirectRun();
    void fetchPartnerCard(effectiveHandle);
  }, [effectiveHandle, canReadBots, fetchPartnerCard]);

  // ----- Live workbench events & foreground visibility refresh -----
  useEffect(() => {
    if (!canReadBots) return;

    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        if (canReadWaits) waitsGatherRef.current?.request();
        if (effectiveHandleRef.current) cardGatherRef.current?.request();
      },
      onBotsChanged: ({ handle }) => {
        const active = effectiveHandleRef.current;
        if (active && (!handle || handle === active)) {
          cardGatherRef.current?.request();
        }
      },
      onDefinitionsUpdated: () => {
        if (!canReadWaits) return;
        waitsGatherRef.current?.request();
        if (effectiveHandleRef.current) cardGatherRef.current?.request();
      },
      onSessionStatus: ({ session_id: sessionId, agent_status: status }) => {
        const partner = botsRef.current.find((b) => b.session_id === sessionId);
        if (!partner) return;
        const isActiveCard = effectiveHandleRef.current === partner.handle;
        const shownFailed =
          partner.last_turn_failed === true ||
          (isActiveCard && cardsRef.current[partner.handle]?.last_turn_failed === true);
        if (status === 'failed' || (status === 'idle' && shownFailed)) {
          rosterGatherRef.current?.request();
          if (isActiveCard) {
            cardGatherRef.current?.request();
          } else if (partner.handle in cardsRef.current) {
            setCardsByHandle((prev) => {
              if (!(partner.handle in prev)) return prev;
              const next = { ...prev };
              delete next[partner.handle];
              return next;
            });
          }
        }
      },
    });

    const onVisibilityChange = () => {
      if (isPageHidden()) return;
      if (canReadWaits) waitsGatherRef.current?.onVisible(true);
      if (effectiveHandleRef.current) cardGatherRef.current?.onVisible(true);
      rosterGatherRef.current?.onVisible(false);
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, canReadBots, canReadWaits]);

  // ----- Navigation handlers -----
  const handleNavigate = useCallback((href: string) => {
    navigate(href);
  }, [navigate]);

  const handleSelectPartner = useCallback((handle: string) => {
    if (!isDesktop) savePhoneScroll();
    navigate(contactCardPath(handle), { state: { fromContactsList: true } });
  }, [isDesktop, navigate, savePhoneScroll]);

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
  const partnerRows = useMemo(
    () => buildPartnerListRows(bots, t, now, { includeRole: canManageOwner }),
    [bots, t, now, canManageOwner],
  );

  const headerState = useMemo(
    () => resolveContactsHeaderState(waitsCounts, canReadWaits, t),
    [waitsCounts, canReadWaits, t],
  );

  const waitsRow = useMemo(
    () => resolveWaitsRowSummary(waitsCounts, canReadWaits, t, { loading: waitsLoading }),
    [waitsCounts, canReadWaits, t, waitsLoading],
  );

  const activePartner = effectiveHandle ? botForHandle(effectiveHandle) ?? null : null;
  const activeCard = effectiveHandle ? cardsByHandle[effectiveHandle] ?? null : null;
  const activeCardLoading =
    effectiveHandle !== null &&
    cardLoadingHandle === effectiveHandle &&
    activeCard === null;
  const activeCardError = effectiveHandle ? cardErrorByHandle[effectiveHandle] ?? null : null;

  const partnerCardModel = useMemo(() => {
    if (!activePartner) return null;
    return resolvePartnerCardModel({
      partner: activePartner,
      card: activeCard,
      canEditSettings: canManageOwner,
      canReadRole: canManageOwner,
      canReadWaits,
      canReadRunning,
      t,
      now,
    });
  }, [
    activePartner,
    activeCard,
    canManageOwner,
    canReadWaits,
    canReadRunning,
    t,
    now,
  ]);

  const detail = effectiveHandle ? (
    <PartnerCardView
      model={partnerCardModel}
      loading={activeCardLoading || (!botsLoaded && !activePartner)}
      error={activeCardError}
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
