import { accessDigestChanged, isAccessDigestChange, recordAccessDigest } from '../accessDigest';
import { rememberAddressReceipt, setAddressStreamProbe } from '../addressRetired';
import { apiFetch, recoverRemoteAuthFromSessionProbe } from '../apiFetch';
import { isAuthorizationSensitiveReadPath } from '../authorizationCache';
import { announceExperimentsChanged, getShownExperiments } from '../experimentsChanged';
import {
  refreshBrowserRestartHintFromVersion,
  shouldReprobeDeviceChannelOnStreamReconnect,
} from '../deviceLinkState';
import {
  getConfirmedHomeIdentity,
  getHomeInvalidationGeneration,
  homeIdentityFromSession,
  invalidateConfirmedHomeIdentity,
  isLiveSessionConfirmed,
  isRemoteHostContext,
  LOCAL_HOME_MARK,
  parseOwnerKey,
  recordLiveAuthSession,
  registerLiveSessionRevalidator,
  subscribeConfirmedHomeIdentity,
  tagSessionInvalidationGeneration,
} from '../homeIdentity';
import { invalidateInFlightGets } from '../inFlightGets';
import { clearLiveSessionTitles } from '../liveSessionTitles';
import { liveStreamVia, setLiveStreamVia } from '../liveStreamVia';
import {
  clearLocalSnapshots,
  forgetLocalSnapshots,
  getLocalSnapshotPrincipal,
} from '../localSnapshots';
import { reportRemoteAuthorizationState } from '../remoteAuth';
import {
  applyLocalStoreSessionActivity,
  noteLocalStoreStreamGap,
  noteLocalStoreStreamState,
  wipeLocalStore,
} from '../localStore';
import {
  hasNativeDeviceLinkV1,
  nativeDirectBaselineState,
  nativeDirectPageHidden,
  onAndroidWorkbenchRouteReady,
  onNativeDirectClosure,
  reportNativeStreamReconnect,
  subscribeNativeDirectBaseline,
  type NativeStreamReconnectReason,
} from '../native';
import { onPageReactivated, type PageReactivationListener } from '../pageActivity';
import { normalizeSessionInfo, type SessionInfo } from '../sessionInfo';
import { rereadVoiceConsent } from '../voiceConsent';
import {
  WorkbenchEventReconnectLoop,
  WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS,
  WORKBENCH_EVENT_WAKE_PROOF_MS,
  WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS,
  declaredWorkbenchHeartbeatInterval,
  isWorkbenchHeartbeatFresh,
  parseWorkbenchHeartbeatInterval,
  pingWorkbenchEventSource,
  streamCoveredGap,
  workbenchEventPingCooldownRemainingMs,
  workbenchEventStaleAfterMs,
  workbenchEventWakeProofDelayMs,
  type WorkbenchControllerLegState,
  type WorkbenchEventConnectionState,
} from '../workbenchEventConnection';
import { createWorkbenchEventSource } from '../workbenchEventSource';
import { createDirectHandoverController } from './directHandover';
import type { ApiTransport } from './transport';
import type { WorkbenchEventEnvelope, WorkbenchEventHandlers } from './types';
import {
  attachWorkbenchDomainEventListeners,
  type AuthorizationChangedPayload,
  type SessionActivityPayload,
} from './workbenchEventListeners';

export type WorkbenchEventsDeps = {
  transport: ApiTransport;
  clearSessionDraftCaches: (sessionId: string) => void;
  syncSessionDrafts: () => void;
};

export type WorkbenchEventsController = {
  readAuthSession: (opts?: { quiet?: boolean }) => Promise<SessionInfo>;
  emitLocalSessionActivity: (data: SessionActivityPayload) => void;
  connectWorkbenchEvents: (handlers: WorkbenchEventHandlers) => () => void;
  mount: () => () => void;
};

export function createWorkbenchEventsController(
  deps: WorkbenchEventsDeps,
): WorkbenchEventsController {
  const { transport, clearSessionDraftCaches, syncSessionDrafts } = deps;

  let eventSource: EventSource | null = null;
  const eventHandlers = new Set<WorkbenchEventHandlers>();
  let eventConnection: { sub_id: number; source?: 'browser' | 'controller' } | null = null;
  let eventControllerLeg: WorkbenchControllerLegState = 'unknown';
  let eventHeartbeatAt: number | null = null;
  let eventHeartbeatInterval = WORKBENCH_EVENT_HEARTBEAT_FALLBACK_MS;
  let eventHeartbeatClockAt: number | null = null;
  let eventHeartbeatWatchdog: ReturnType<typeof setTimeout> | null = null;
  let eventConnectionState: WorkbenchEventConnectionState = 'reconnecting';
  let eventStreamHasConnected = false;
  let eventStreamReconnectReason: NativeStreamReconnectReason | null = null;
  let eventReconnectLoop: WorkbenchEventReconnectLoop | null = null;
  let remoteReader: string | null = null;
  const wakeBurstState: { announcedAt: number; timer: number | null } = {
    announcedAt: -Infinity,
    timer: null,
  };
  let eventPingSupported = false;
  let eventWakeProof: {
    timer: ReturnType<typeof setTimeout> | null;
    mode: 'ping' | 'fallback';
    baselineHeartbeatSeq: number;
    baselineFrameSeq: number;
  } | null = null;
  let eventLastPingAt: number | null = null;
  let eventLastFrameAt: number | null = null;
  let eventHeartbeatSeq = 0;
  let eventFrameSeq = 0;
  let serviceReconnectPending = false;
  let browserRestartHintRefreshController: AbortController | null = null;

  const dispatchToWorkbenchHandlers = (dispatch: (handlers: WorkbenchEventHandlers) => void) => {
    for (const handlers of Array.from(eventHandlers)) {
      dispatch(handlers);
    }
  };

  /** What an authorization change voids, whether its event arrived or the
   *  access digest found one no event delivered: every authorization-sensitive
   *  read, every local snapshot, and each surface's view of what it may show. */
  const applyAuthorizationChange = (
    data: AuthorizationChangedPayload,
    envelope?: WorkbenchEventEnvelope,
  ): Promise<void> => {
    transport.clearReadCacheMatching(isAuthorizationSensitiveReadPath);
    clearLiveSessionTitles();
    const cleared = clearLocalSnapshots();
    dispatchToWorkbenchHandlers((handlers) => {
      if (envelope) handlers.onAny?.(envelope);
      handlers.onAuthorizationChanged?.(data);
    });
    return cleared;
  };

  const checkAccessDigest = async (session: SessionInfo) => {
    if (session.remote && session.authenticated && session.authorization_state === 'unavailable') return;
    const current = session.remote && session.authenticated && session.authorization_state === 'current' ? session : null;
    remoteReader = current?.author_id ?? null;
    const reader = current?.author_id;
    const digest = current?.access_digest;
    if (!reader || !digest) return;
    if (accessDigestChanged(reader, digest)) await applyAuthorizationChange({});
    recordAccessDigest(reader, digest);
  };

  const readAuthSession = async ({ quiet = false }: { quiet?: boolean } = {}): Promise<SessionInfo> => {
    const startInvalidationGen = getHomeInvalidationGeneration();
    const payload: unknown = quiet
      ? await apiFetch('/api/session').then((res) => {
        if (!res.ok) throw new Error(`Request failed: /api/session (${res.status})`);
        return res.json();
      })
      : await transport.getJson('/api/session');
    const session = normalizeSessionInfo(payload);
    // Tag the returned SessionInfo with the invalidation generation captured when
    // the read started so InstanceAuthorizationProvider cannot re-confirm a stale
    // pre-invalidation answer when it later commits that session object.
    tagSessionInvalidationGeneration(session, startInvalidationGen);
    // If a quiet background recheck (stream reconnect or foreground resume)
    // discovers a DIFFERENT remote reader or home than currently rendered in
    // InstanceAuthorizationProvider, do NOT enable sending under the new
    // principal while the open composer still belongs to the previous reader.
    // Trigger AuthGuard to re-read /api/session and reconcile the UI first.
    const nextIdentity = homeIdentityFromSession(session);
    const rawDisplayedOwner = getLocalSnapshotPrincipal();
    const displayedOwner = parseOwnerKey(rawDisplayedOwner);
    const displayedPrincipal = displayedOwner?.principal ?? rawDisplayedOwner;
    const homeChanged = Boolean(
      nextIdentity
      && nextIdentity.homeMark !== LOCAL_HOME_MARK
      && displayedOwner
      && displayedOwner.homeMark !== nextIdentity.homeMark,
    );
    const principalChanged = Boolean(
      nextIdentity
      && nextIdentity.homeMark !== LOCAL_HOME_MARK
      && (
        (displayedPrincipal && displayedPrincipal !== nextIdentity.principal)
        || (remoteReader && remoteReader !== nextIdentity.principal)
      ),
    );
    if (quiet && (homeChanged || principalChanged)) {
      invalidateConfirmedHomeIdentity();
      if (homeChanged) {
        // Different home answered on this already-open document: permanently seal it.
        recordLiveAuthSession(session);
      }
      reportRemoteAuthorizationState('changed');
      await applyAuthorizationChange({});
      return session;
    }
    recordLiveAuthSession(session, startInvalidationGen);
    if (quiet) {
      const shown = getShownExperiments();
      if (
        shown
        && (!session.remote || (session.authenticated && session.authorization_state === 'current'))
        && (session.revise_latest === true) !== shown.revise_latest
      ) {
        announceExperimentsChanged();
      }
    }
    if (session.remote && session.authenticated && session.authorization_state === 'revoked') {
      void forgetLocalSnapshots();
    }
    if (session.remote && !session.authenticated) {
      clearLiveSessionTitles();
      void wipeLocalStore();
    }
    void checkAccessDigest(session);
    return session;
  };

  const announceStreamGap = ({ evictInFlight = true }: { evictInFlight?: boolean } = {}) => {
    if (evictInFlight) invalidateInFlightGets();
    const current = getConfirmedHomeIdentity();
    const shouldRevalidateRemote =
      isRemoteHostContext()
      && !(current && current.homeMark === LOCAL_HOME_MARK)
      && (current !== null || remoteReader !== null);
    if (shouldRevalidateRemote) {
      invalidateConfirmedHomeIdentity();
    }
    noteLocalStoreStreamGap();
    clearLiveSessionTitles();
    if (shouldRevalidateRemote || remoteReader || getShownExperiments() !== null) {
      void readAuthSession({ quiet: true }).catch(() => undefined);
    }
    rereadVoiceConsent();
    if (shouldReprobeDeviceChannelOnStreamReconnect()) {
      void import('../deviceLink')
        .then((mod) => mod.reprobeDeviceChannelOnStreamReconnect(apiFetch))
        .catch(() => undefined);
    }
    dispatchToWorkbenchHandlers((handlers) => handlers.onConnected?.());
  };

  const refreshBrowserRestartHintOnControllerConnect = () => {
    if (hasNativeDeviceLinkV1() || browserRestartHintRefreshController) return;
    const controller = new AbortController();
    browserRestartHintRefreshController = controller;
    void refreshBrowserRestartHintFromVersion(controller.signal, () => {
      transport.deleteReadCacheKey('/api/version');
    })
      .catch(() => undefined)
      .finally(() => {
        if (browserRestartHintRefreshController === controller) {
          browserRestartHintRefreshController = null;
        }
      });
  };

  const emitLocalSessionActivity = (data: SessionActivityPayload) => {
    if (data.session_id) transport.clearSessionReadCache(data.session_id);
    applyLocalStoreSessionActivity(data);
    dispatchToWorkbenchHandlers((handlers) => handlers.onSessionActivity?.(data));
  };

  const setWorkbenchEventConnectionState = (state: WorkbenchEventConnectionState) => {
    if (eventConnectionState === state) return;
    const previous = eventConnectionState;
    eventConnectionState = state;
    if (state === 'connected') {
      if (eventStreamHasConnected && previous === 'reconnecting') {
        reportNativeStreamReconnect(eventStreamReconnectReason ?? 'other');
        eventStreamReconnectReason = null;
      }
      eventStreamHasConnected = true;
    }
    noteLocalStoreStreamState(state === 'connected');
    dispatchToWorkbenchHandlers((handlers) => handlers.onConnectionState?.(state));
  };

  const clearWorkbenchWakeProof = () => {
    const proof = eventWakeProof;
    if (!proof) return;
    if (proof.timer !== null) clearTimeout(proof.timer);
    eventWakeProof = null;
  };

  const noteWorkbenchStreamFrame = (kind: 'heartbeat' | 'other') => {
    eventLastFrameAt = Date.now();
    eventFrameSeq += 1;
    if (kind === 'heartbeat') eventHeartbeatSeq += 1;
    const proof = eventWakeProof;
    if (!proof) return;
    if (kind === 'heartbeat' || proof.mode === 'fallback') {
      clearWorkbenchWakeProof();
    }
  };

  const parseWorkbenchEnvelope = <T,>(raw: string): WorkbenchEventEnvelope<T> | null => {
    try {
      const parsed = JSON.parse(raw) as WorkbenchEventEnvelope<T>;
      noteWorkbenchStreamFrame('other');
      return parsed;
    } catch (err) {
      console.error('[workbench-events] parse failed', err, raw);
      return null;
    }
  };

  const clearWorkbenchHeartbeatWatchdog = () => {
    if (eventHeartbeatWatchdog === null) return;
    clearTimeout(eventHeartbeatWatchdog);
    eventHeartbeatWatchdog = null;
  };

  const closeActiveWorkbenchEventSource = () => {
    const source = eventSource;
    eventSource = null;
    source?.close();
    eventConnection = null;
    setLiveStreamVia(null);
    eventControllerLeg = 'unknown';
    eventHeartbeatAt = null;
    eventHeartbeatClockAt = null;
    eventPingSupported = false;
    eventLastPingAt = null;
    eventLastFrameAt = null;
    clearWorkbenchWakeProof();
    clearWorkbenchHeartbeatWatchdog();
    invalidateInFlightGets();
  };

  const workbenchEventHandshake = () => {
    const connection = eventConnection;
    if (!connection) return null;
    if (connection.source === 'controller' && eventControllerLeg !== 'connected') return null;
    return connection;
  };

  const isWorkbenchBrowserLegLive = () =>
    eventSource?.readyState === EventSource.OPEN &&
    workbenchEventHandshake() !== null &&
    isWorkbenchHeartbeatFresh(
      eventHeartbeatAt ?? eventHeartbeatClockAt,
      eventHeartbeatInterval,
      Date.now(),
    );

  const noteStreamReconnectReason = (reason: NativeStreamReconnectReason, { overwrite = false } = {}) => {
    if (!eventStreamHasConnected) return;
    if (overwrite || eventStreamReconnectReason === null) {
      eventStreamReconnectReason = reason;
    }
  };

  const failWorkbenchEventStream = (reason: NativeStreamReconnectReason = 'other') => {
    if (eventStreamHasConnected) serviceReconnectPending = true;
    noteStreamReconnectReason(reason, { overwrite: reason === 'link_ended' });
    closeActiveWorkbenchEventSource();
    setWorkbenchEventConnectionState('reconnecting');
    dispatchToWorkbenchHandlers((handlers) => handlers.onEventBridgeStatus?.({ connected: false }));
    getWorkbenchEventReconnectLoop().failed();
  };

  const armWorkbenchHeartbeatWatchdog = () => {
    clearWorkbenchHeartbeatWatchdog();
    const clockAt = eventHeartbeatClockAt;
    if (clockAt === null) return;
    const staleAt = clockAt + workbenchEventStaleAfterMs(eventHeartbeatInterval);
    eventHeartbeatWatchdog = setTimeout(() => {
      eventHeartbeatWatchdog = null;
      if (document.visibilityState !== 'visible') return;
      if (isWorkbenchBrowserLegLive()) {
        armWorkbenchHeartbeatWatchdog();
        return;
      }
      failWorkbenchEventStream('liveness');
    }, Math.max(0, staleAt - Date.now()));
  };

  const declareWorkbenchHeartbeatCadence = (intervalMs: number) => {
    eventHeartbeatInterval = intervalMs;
    eventHeartbeatClockAt = Date.now();
    armWorkbenchHeartbeatWatchdog();
  };

  const stampWorkbenchHeartbeat = (intervalMs?: number) => {
    const now = Date.now();
    eventHeartbeatAt = now;
    eventHeartbeatClockAt = now;
    if (intervalMs !== undefined) eventHeartbeatInterval = intervalMs;
    noteWorkbenchStreamFrame('heartbeat');
    armWorkbenchHeartbeatWatchdog();
  };

  const armWorkbenchWakeProof = (source: EventSource, survivedTheGap: boolean) => {
    if (
      eventSource !== source
      || source.readyState !== EventSource.OPEN
      || eventWakeProof !== null
    ) return;
    const now = Date.now();
    const lastHeartbeatAt = eventHeartbeatAt;
    const canPing = eventPingSupported;
    if (survivedTheGap && (!canPing || (lastHeartbeatAt !== null && now - lastHeartbeatAt < WORKBENCH_EVENT_WAKE_PROOF_MS))) {
      return;
    }

    const hasProofArrival = (mode: 'ping' | 'fallback', baselineHeartbeatSeq: number, baselineFrameSeq: number) => (
      mode === 'ping'
        ? eventHeartbeatSeq > baselineHeartbeatSeq && eventHeartbeatAt !== null
        : eventFrameSeq > baselineFrameSeq && eventLastFrameAt !== null
    );

    const scheduleFinalRecycle = (
      mode: 'ping' | 'fallback',
      baselineHeartbeatSeq: number,
      baselineFrameSeq: number,
      delayMs: number,
    ) => {
      const proof = {
        timer: null as ReturnType<typeof setTimeout> | null,
        mode,
        baselineHeartbeatSeq,
        baselineFrameSeq,
      };
      eventWakeProof = proof;
      proof.timer = setTimeout(() => {
        if (eventWakeProof !== proof) return;
        proof.timer = setTimeout(() => {
          if (eventWakeProof !== proof) return;
          eventWakeProof = null;
          if (
            eventSource !== source
            || document.visibilityState !== 'visible'
            || hasProofArrival(mode, baselineHeartbeatSeq, baselineFrameSeq)
          ) return;
          failWorkbenchEventStream('liveness');
          getWorkbenchEventReconnectLoop().wake();
        }, 0);
      }, delayMs);
    };

    const scheduleFallback = (atNow: number) => {
      const clockAt = eventHeartbeatAt ?? eventHeartbeatClockAt;
      if (survivedTheGap || clockAt === null) return;
      scheduleFinalRecycle(
        'fallback',
        eventHeartbeatSeq,
        eventFrameSeq,
        workbenchEventWakeProofDelayMs({
          pingSent: false,
          lastClockAt: clockAt,
          intervalMs: eventHeartbeatInterval,
          now: atNow,
        }),
      );
    };

    const startPingProof = (atNow: number) => {
      const baselineHeartbeatSeq = eventHeartbeatSeq;
      const baselineFrameSeq = eventFrameSeq;
      const pingSent = pingWorkbenchEventSource(source);
      if (!pingSent) {
        scheduleFallback(atNow);
        return;
      }
      eventLastPingAt = atNow;
      const proof = {
        timer: null as ReturnType<typeof setTimeout> | null,
        mode: 'ping' as const,
        baselineHeartbeatSeq,
        baselineFrameSeq,
      };
      eventWakeProof = proof;
      proof.timer = setTimeout(() => {
        if (eventWakeProof !== proof) return;
        if (
          eventSource !== source
          || source.readyState !== EventSource.OPEN
          || document.visibilityState !== 'visible'
          || hasProofArrival('ping', baselineHeartbeatSeq, baselineFrameSeq)
        ) {
          eventWakeProof = null;
          return;
        }
        const retryNow = Date.now();
        if (
          workbenchEventPingCooldownRemainingMs({
            lastPingAt: eventLastPingAt,
            lastHeartbeatAt: eventHeartbeatAt,
            now: retryNow,
          }) === 0
        ) {
          if (pingWorkbenchEventSource(source)) {
            eventLastPingAt = retryNow;
          }
        }
        scheduleFinalRecycle(
          'ping',
          baselineHeartbeatSeq,
          baselineFrameSeq,
          WORKBENCH_EVENT_WAKE_PROOF_RETRY_MS,
        );
      }, WORKBENCH_EVENT_WAKE_PROOF_MS);
    };

    if (canPing) {
      const cooldownMs = workbenchEventPingCooldownRemainingMs({
        lastPingAt: eventLastPingAt,
        lastHeartbeatAt,
        now,
      });
      if (cooldownMs > 0) {
        const proof = {
          timer: null as ReturnType<typeof setTimeout> | null,
          mode: 'ping' as const,
          baselineHeartbeatSeq: eventHeartbeatSeq,
          baselineFrameSeq: eventFrameSeq,
        };
        eventWakeProof = proof;
        proof.timer = setTimeout(() => {
          if (eventWakeProof !== proof) return;
          eventWakeProof = null;
          if (
            eventSource !== source
            || source.readyState !== EventSource.OPEN
            || document.visibilityState !== 'visible'
            || hasProofArrival('ping', proof.baselineHeartbeatSeq, proof.baselineFrameSeq)
          ) return;
          startPingProof(Date.now());
        }, cooldownMs);
        return;
      }
      startPingProof(now);
      return;
    }

    scheduleFallback(now);
  };

  function reconnectWorkbenchEventSource(): void {
    if (eventHandlers.size === 0) return;
    closeActiveWorkbenchEventSource();
    openWorkbenchEventSource();
  }

  function getWorkbenchEventReconnectLoop(): WorkbenchEventReconnectLoop {
    if (!eventReconnectLoop) {
      eventReconnectLoop = new WorkbenchEventReconnectLoop({
        reconnect: reconnectWorkbenchEventSource,
        isVisible: () => document.visibilityState === 'visible',
        isBrowserLegLive: isWorkbenchBrowserLegLive,
      });
    }
    return eventReconnectLoop;
  }

  const rebuildWorkbenchEventsAfterClosure = (reason: NativeStreamReconnectReason = 'link_ended') => {
    if (eventHandlers.size === 0) return;
    failWorkbenchEventStream(reason);
    getWorkbenchEventReconnectLoop().wake();
  };

  const directHandover = createDirectHandoverController({
    hasEventSubscribers: () => eventHandlers.size > 0,
    closeActiveStream: closeActiveWorkbenchEventSource,
    setReconnecting: () => setWorkbenchEventConnectionState('reconnecting'),
    noteReconnectReason: (reason) => noteStreamReconnectReason(reason),
    rebuildAfterClosure: rebuildWorkbenchEventsAfterClosure,
  });

  function openWorkbenchEventSource(): void {
    if (
      eventSource ||
      eventHandlers.size === 0 ||
      document.visibilityState !== 'visible'
    ) return;
    const directState = nativeDirectBaselineState();
    if (directState === 'pending' || directState === 'unavailable') return;

    let source: EventSource;
    try {
      source = createWorkbenchEventSource('/api/events');
    } catch (err) {
      noteStreamReconnectReason('error');
      setWorkbenchEventConnectionState('reconnecting');
      getWorkbenchEventReconnectLoop().failed();
      const event = err instanceof Event ? err : new Event('error');
      dispatchToWorkbenchHandlers((handlers) => handlers.onError?.(event));
      return;
    }

    eventSource = source;
    setAddressStreamProbe(() => eventSource?.readyState === EventSource.OPEN);
    setWorkbenchEventConnectionState('reconnecting');
    getWorkbenchEventReconnectLoop().attemptStarted();
    source.addEventListener('connected', (e: MessageEvent) => {
      if (eventSource !== source) return;
      noteWorkbenchStreamFrame('other');
      try {
        const parsed = JSON.parse(e.data) as {
          sub_id?: number;
          interval_ms?: unknown;
          via?: unknown;
          ping?: unknown;
          address_receipt?: unknown;
          type?: string;
          data?: unknown;
        };
        const sourceKind = typeof parsed.sub_id === 'number' ? 'browser' : 'controller';
        if (sourceKind === 'browser') {
          eventPingSupported = parsed.ping === true;
          rememberAddressReceipt(parsed.address_receipt);
          directHandover.onBrowserStreamConnected(parsed.via);
        }
        eventConnection = {
          sub_id: typeof parsed.sub_id === 'number' ? parsed.sub_id : -1,
          source: sourceKind,
        };
        const declaredIntervalMs = declaredWorkbenchHeartbeatInterval(parsed.interval_ms);
        if (declaredIntervalMs !== undefined) declareWorkbenchHeartbeatCadence(declaredIntervalMs);
        if (sourceKind === 'controller') {
          eventControllerLeg = 'connected';
          setWorkbenchEventConnectionState('connected');
          dispatchToWorkbenchHandlers((handlers) => handlers.onEventBridgeStatus?.({ connected: true }));
        }
      } catch (err) {
        console.error('[workbench-events] connected parse failed', err, e.data);
        eventConnection = null;
      }
      if (eventConnection) {
        getWorkbenchEventReconnectLoop().streamOpened();
        announceStreamGap();
      }
    });
    source.addEventListener('heartbeat', (e: MessageEvent) => {
      if (eventSource !== source) return;
      let intervalMs: number | undefined;
      try {
        const payload = JSON.parse(e.data) as { interval_ms?: unknown };
        intervalMs = parseWorkbenchHeartbeatInterval(payload.interval_ms);
      } catch {
        // The frame arrived, which is what matters; keep the current cadence.
      }
      stampWorkbenchHeartbeat(intervalMs);
    });

    attachWorkbenchDomainEventListeners({
      source,
      isActiveSource: () => eventSource === source,
      transport,
      clearSessionDraftCaches,
      noteStreamFrame: noteWorkbenchStreamFrame,
      parseEnvelope: parseWorkbenchEnvelope,
      dispatch: dispatchToWorkbenchHandlers,
      applyAuthorizationChange,
      onBridgeStatus: (connected, envelope) => {
        getWorkbenchEventReconnectLoop().streamOpened();
        const previousLeg = eventControllerLeg;
        eventControllerLeg = connected ? 'connected' : 'disconnected';
        if (!connected) serviceReconnectPending = true;
        setWorkbenchEventConnectionState(connected ? 'connected' : 'reconnecting');
        dispatchToWorkbenchHandlers((handlers) => {
          handlers.onAny?.(envelope);
          handlers.onEventBridgeStatus?.(envelope.data);
        });
        if (previousLeg === 'disconnected' && connected) {
          announceStreamGap();
        }
        if (connected && (previousLeg === 'disconnected' || serviceReconnectPending)) {
          serviceReconnectPending = false;
          refreshBrowserRestartHintOnControllerConnect();
        }
      },
    });

    source.onerror = (err) => {
      if (eventSource !== source) return;
      failWorkbenchEventStream('error');
      if (!nativeDirectPageHidden()) {
        void apiFetch('/api/session', { cache: 'no-store' })
          .then(recoverRemoteAuthFromSessionProbe)
          .catch(() => undefined);
      }
      dispatchToWorkbenchHandlers((handlers) => handlers.onError?.(err));
    };
  }

  const ensureWorkbenchEventSource = () => {
    getWorkbenchEventReconnectLoop();
    openWorkbenchEventSource();
  };

  const stopWorkbenchEventSource = () => {
    closeActiveWorkbenchEventSource();
    eventReconnectLoop?.stop();
    eventReconnectLoop = null;
    eventStreamHasConnected = false;
    eventStreamReconnectReason = null;
    serviceReconnectPending = false;
    browserRestartHintRefreshController?.abort();
    browserRestartHintRefreshController = null;
    setWorkbenchEventConnectionState('reconnecting');
  };

  const wakeWorkbenchEvents: PageReactivationListener = (awaySince) => {
    if (eventHandlers.size === 0 || document.visibilityState !== 'visible') return;
    const sourceBeforeWake = eventSource;
    const survivedTheGap = streamCoveredGap({
      browserLegLive: isWorkbenchBrowserLegLive(),
      lastHeartbeatAt: eventHeartbeatAt,
      controllerLeg: eventControllerLeg,
      awaySince,
      intervalMs: eventHeartbeatInterval,
      now: Date.now(),
    });
    if (!isWorkbenchBrowserLegLive()) {
      noteStreamReconnectReason('liveness');
    }
    getWorkbenchEventReconnectLoop().wake();
    armWorkbenchHeartbeatWatchdog();
    if (sourceBeforeWake && eventSource === sourceBeforeWake) {
      armWorkbenchWakeProof(sourceBeforeWake, survivedTheGap);
    }
    if (!survivedTheGap) {
      wakeBurstState.announcedAt = Date.now();
      if (wakeBurstState.timer !== null) window.clearTimeout(wakeBurstState.timer);
      wakeBurstState.timer = window.setTimeout(() => {
        wakeBurstState.timer = null;
        wakeBurstState.announcedAt = -Infinity;
      }, 0);
      if (awaySince !== null) {
        invalidateInFlightGets((_path, startedAt, startedWhileActive) => (
          !startedWhileActive || startedAt < awaySince
        ));
        announceStreamGap({ evictInFlight: false });
      } else {
        announceStreamGap();
      }
    }
  };

  const connectWorkbenchEvents = (handlers: WorkbenchEventHandlers) => {
    eventHandlers.add(handlers);
    ensureWorkbenchEventSource();
    queueMicrotask(() => {
      if (eventHandlers.has(handlers)) {
        handlers.onConnectionState?.(eventConnectionState);
      }
    });
    if (eventControllerLeg === 'connected') {
      queueMicrotask(() => {
        if (eventHandlers.has(handlers)) {
          handlers.onEventBridgeStatus?.({ connected: true });
        }
      });
    }
    return () => {
      eventHandlers.delete(handlers);
      if (eventHandlers.size === 0) {
        stopWorkbenchEventSource();
      }
    };
  };

  const mount = () => {
    const onStorageAccessDigest = (event: StorageEvent) => {
      if (isAccessDigestChange(event)) void applyAuthorizationChange({});
    };
    window.addEventListener('storage', onStorageAccessDigest);

    const resetWakeCoalesce = () => {
      if (wakeBurstState.timer !== null) {
        window.clearTimeout(wakeBurstState.timer);
        wakeBurstState.timer = null;
      }
      wakeBurstState.announcedAt = -Infinity;
      invalidateInFlightGets();
    };
    const wakeIfVisible: PageReactivationListener = (awaySince) => {
      if (document.visibilityState !== 'visible') return;
      const sameWakeBurst =
        wakeBurstState.timer !== null
        && (awaySince === null || awaySince < wakeBurstState.announcedAt);
      if (sameWakeBurst) return;
      wakeWorkbenchEvents(awaySince);
      const current = getConfirmedHomeIdentity();
      if (!isRemoteHostContext() || (current && current.homeMark === LOCAL_HOME_MARK)) {
        syncSessionDrafts();
        return;
      }
      // Remote or unconfirmed session: revalidate live /api/session before any
      // queued draft PUT may leave the browser.
      invalidateConfirmedHomeIdentity();
      void readAuthSession({ quiet: true })
        .then(() => {
          if (document.visibilityState === 'visible' && isLiveSessionConfirmed()) {
            syncSessionDrafts();
          }
        })
        .catch(() => undefined);
    };
    const wakeFromNetwork = () => wakeIfVisible(null);
    const clearWakeProofOnHide = () => {
      if (document.visibilityState !== 'hidden') return;
      clearWorkbenchWakeProof();
    };
    const stopReactivation = onPageReactivated(wakeIfVisible);
    document.addEventListener('visibilitychange', clearWakeProofOnHide);
    window.addEventListener('online', wakeFromNetwork);
    window.addEventListener('offline', resetWakeCoalesce);
    const stopAndroidRouteReady = onAndroidWorkbenchRouteReady((direct) => {
      if (!eventSource || document.visibilityState !== 'visible' || liveStreamVia() === (direct ? 'direct' : 'other')) return;
      rebuildWorkbenchEventsAfterClosure('other');
    });
    const stopDirectClosures = onNativeDirectClosure(() => rebuildWorkbenchEventsAfterClosure('link_ended'));
    const stopDirectHandover = directHandover.mount();
    const stopDirectBaseline = subscribeNativeDirectBaseline(() => {
      if (nativeDirectBaselineState() === 'ready') ensureWorkbenchEventSource();
    });
    const stopConfirmedSync = subscribeConfirmedHomeIdentity(() => {
      if (document.visibilityState === 'visible' && isLiveSessionConfirmed()) {
        syncSessionDrafts();
      }
    });
    registerLiveSessionRevalidator(() =>
      readAuthSession({ quiet: true })
        .then((session) => homeIdentityFromSession(session))
        .catch(() => null),
    );
    if (document.visibilityState === 'visible' && (!isRemoteHostContext() || isLiveSessionConfirmed())) {
      syncSessionDrafts();
    }

    return () => {
      registerLiveSessionRevalidator(null);
      window.removeEventListener('storage', onStorageAccessDigest);
      stopConfirmedSync();
      stopReactivation();
      stopAndroidRouteReady();
      stopDirectClosures();
      stopDirectHandover();
      stopDirectBaseline();
      document.removeEventListener('visibilitychange', clearWakeProofOnHide);
      window.removeEventListener('online', wakeFromNetwork);
      window.removeEventListener('offline', resetWakeCoalesce);
      if (wakeBurstState.timer !== null) {
        window.clearTimeout(wakeBurstState.timer);
        wakeBurstState.timer = null;
      }
      wakeBurstState.announcedAt = -Infinity;
      stopWorkbenchEventSource();
    };
  };

  return {
    readAuthSession,
    emitLocalSessionActivity,
    connectWorkbenchEvents,
    mount,
  };
}
