// 通讯录 (Contacts) container: reads partners via `useBots()`, the active partner's card via
// `GET /api/bots/<handle>/card`, and global wait counts via `GET /api/harness/waits/counts`.
// Respects capabilities (never fetches or renders waits/running for unauthorized readers),
// keeps list order still while touched/hovered, and restores phone list scroll on Back.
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
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
} from './contactsModel';
import { ContactsPageView } from './ContactsPageView';
import { PartnerCardView } from './PartnerCardView';

function scrollOwner(root: HTMLElement | null): HTMLElement | null {
  if (!root) return null;
  const shell = root.closest<HTMLElement>(`#${APP_SHELL_SCROLL_ID}`);
  if (shell && getComputedStyle(shell).overflowY !== 'visible') return shell;
  return root.ownerDocument.scrollingElement as HTMLElement | null;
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
  const { bots, loaded: botsLoaded, botForHandle, holdOrder } = useBots();
  const minute = useMinute();
  const now = useMemo(() => Date.now(), [minute]);

  const canManageOwner = capabilities.is_instance_owner === true;
  const canReadBots = capabilities.can_read_instance === true || canManageOwner;
  const canReadWaits = capabilities.can_chat === true;
  const canReadRunning = capabilities.can_use_agents === true;

  const routeHandle = propHandle ?? params.handle ?? null;
  const detailOpen = routeHandle !== null;
  const effectiveHandle = routeHandle ?? (isDesktop ? (bots[0]?.handle ?? null) : null);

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

  // Live session status overrides received AFTER mount so a newly failed or newly recovered
  // turn updates immediately without letting an initial idle fixture clobber `last_turn_failed`.
  const [failedOverrides, setFailedOverrides] = useState<Record<string, boolean>>({});
  const botsRef = useRef(bots);
  useEffect(() => {
    botsRef.current = bots;
  }, [bots]);

  // ----- Waits counts (`GET /api/harness/waits/counts`) -----
  const [waitsCounts, setWaitsCounts] = useState<HarnessWaitsCounts | null>(null);
  const [waitsLoading, setWaitsLoading] = useState(false);
  const waitsCountsRef = useRef<HarnessWaitsCounts | null>(null);
  const waitsReqRef = useRef(0);
  useEffect(() => {
    waitsCountsRef.current = waitsCounts;
  }, [waitsCounts]);

  const fetchWaitsCounts = useCallback(async (opts?: { cache?: boolean }) => {
    if (!canReadWaits) return;
    const req = ++waitsReqRef.current;
    if (waitsCountsRef.current === null) setWaitsLoading(true);
    try {
      const result = await api.getHarnessWaitsCounts({ cache: opts?.cache ?? false, handleError: false });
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

  useEffect(() => {
    if (!canReadWaits) {
      waitsReqRef.current += 1;
      setWaitsCounts(null);
      setWaitsLoading(false);
      return;
    }
    void fetchWaitsCounts({ cache: false });
  }, [canReadWaits, fetchWaitsCounts]);

  // ----- Active partner card (`GET /api/bots/<handle>/card`) -----
  const [cardsByHandle, setCardsByHandle] = useState<Record<string, BotCard>>({});
  const [cardLoadingHandle, setCardLoadingHandle] = useState<string | null>(null);
  const [cardErrorByHandle, setCardErrorByHandle] = useState<Record<string, string | null>>({});
  const cardReqRef = useRef(0);
  const cardsRef = useRef(cardsByHandle);
  useEffect(() => {
    cardsRef.current = cardsByHandle;
  }, [cardsByHandle]);

  const fetchPartnerCard = useCallback(async (handle: string, opts?: { cache?: boolean }) => {
    if (!canReadBots) return;
    const req = ++cardReqRef.current;
    const hasCached = handle in cardsRef.current;
    if (!hasCached) setCardLoadingHandle(handle);
    try {
      const card = await api.getBotCard(handle, { cache: opts?.cache ?? false, handleError: false });
      if (req !== cardReqRef.current) return;
      setCardsByHandle((prev) => ({ ...prev, [handle]: card }));
      setCardErrorByHandle((prev) => (prev[handle] ? { ...prev, [handle]: null } : prev));
      if (card.last_turn_failed !== undefined) {
        setFailedOverrides((prev) => {
          if (!(handle in prev)) return prev;
          const next = { ...prev };
          delete next[handle];
          return next;
        });
      }
    } catch {
      if (req !== cardReqRef.current) return;
      setCardErrorByHandle((prev) => ({ ...prev, [handle]: t('contacts.card.loadFailed') }));
    } finally {
      if (req === cardReqRef.current) {
        setCardLoadingHandle((prev) => (prev === handle ? null : prev));
      }
    }
  }, [api, canReadBots, t]);

  useEffect(() => {
    if (!effectiveHandle || !canReadBots) {
      cardReqRef.current += 1;
      setCardLoadingHandle(null);
      return;
    }
    void fetchPartnerCard(effectiveHandle, { cache: false });
  }, [effectiveHandle, canReadBots, fetchPartnerCard]);

  // ----- Live workbench events & foreground visibility refresh -----
  const effectiveHandleRef = useRef(effectiveHandle);
  useEffect(() => {
    effectiveHandleRef.current = effectiveHandle;
  }, [effectiveHandle]);

  useEffect(() => {
    if (!canReadBots) return;
    const handleForSession = (sessionId: string): string | null => {
      const found = botsRef.current.find((b) => b.session_id === sessionId);
      return found ? found.handle : null;
    };

    const disconnect = api.connectWorkbenchEvents({
      onConnected: () => {
        if (canReadWaits) void fetchWaitsCounts({ cache: false });
        if (effectiveHandleRef.current) void fetchPartnerCard(effectiveHandleRef.current, { cache: false });
      },
      onBotsChanged: () => {
        if (effectiveHandleRef.current) void fetchPartnerCard(effectiveHandleRef.current, { cache: false });
      },
      onDefinitionsUpdated: () => {
        if (!canReadWaits) return;
        void fetchWaitsCounts({ cache: false });
        if (effectiveHandleRef.current) void fetchPartnerCard(effectiveHandleRef.current, { cache: false });
      },
      onRunsUpdated: () => {
        if (!canReadWaits) return;
        void fetchWaitsCounts({ cache: false });
        if (effectiveHandleRef.current) void fetchPartnerCard(effectiveHandleRef.current, { cache: false });
      },
      onSessionStatus: ({ session_id: sessionId, agent_status: status }) => {
        const handle = handleForSession(sessionId);
        if (!handle) return;
        if (status === 'failed') {
          setFailedOverrides((prev) => (prev[handle] === true ? prev : { ...prev, [handle]: true }));
        } else if (status === 'idle') {
          setFailedOverrides((prev) => (prev[handle] === false ? prev : { ...prev, [handle]: false }));
        }
        if (effectiveHandleRef.current === handle && status !== 'running') {
          void fetchPartnerCard(handle, { cache: false });
        }
      },
      onTurnEnd: ({ session_id: sessionId }) => {
        const handle = handleForSession(sessionId);
        if (handle && effectiveHandleRef.current === handle) {
          void fetchPartnerCard(handle, { cache: false });
        }
      },
    });

    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return;
      if (canReadWaits) void fetchWaitsCounts({ cache: false });
      if (effectiveHandleRef.current) void fetchPartnerCard(effectiveHandleRef.current, { cache: false });
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, canReadBots, canReadWaits, fetchPartnerCard, fetchWaitsCounts]);

  // ----- Navigation handlers -----
  const handleNavigate = useCallback((href: string) => {
    navigate(href);
  }, [navigate]);

  const handleSelectPartner = useCallback((handle: string) => {
    if (!isDesktop) savePhoneScroll();
    navigate(contactCardPath(handle), { state: { fromContactsList: true } });
  }, [isDesktop, navigate, savePhoneScroll]);

  const openedFromList = Boolean(
    location.state && typeof location.state === 'object' && (location.state as { fromContactsList?: unknown }).fromContactsList === true,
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
    () => buildPartnerListRows(bots, t, now, failedOverrides),
    [bots, t, now, failedOverrides],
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
      lastTurnFailedOverride: effectiveHandle ? failedOverrides[effectiveHandle] : undefined,
      canEditSettings: canManageOwner,
      canReadWaits,
      canReadRunning,
      allowEmptyInterrupt: false,
      t,
      now,
    });
  }, [
    activePartner,
    activeCard,
    effectiveHandle,
    failedOverrides,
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
