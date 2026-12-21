import { useCallback, useEffect, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { getLocalSnapshotEpoch } from '@/lib/localSnapshots';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import {
  boardFeedApi,
  type BoardBot,
  type BoardOmittedByState,
  type BoardSession,
} from './boardFeed';
import { subscribeLocalEnvelopeMutation } from './envelopesApi';
import {
  createReadThrottle,
  isDocumentHidden,
  streamConnectHandlers,
  type ReadPriority,
  type ReadThrottle,
} from './readThrottle';
import { createBoardSummaryCache } from './summaryCache';
import { useWhiteboardEnabled } from './useWhiteboardEnabled';

export interface UseBoardOptions {
  /** Overrides `useWhiteboardEnabled()`. When false, stays completely inert (no fetch, no SSE). */
  enabled?: boolean;
}

export interface UseBoardResult {
  /** True only when enabled and the server confirmed `GET /api/board` is active. */
  enabled: boolean;
  loading: boolean;
  bots: BoardBot[];
  sessions: BoardSession[];
  /** True uncapped Session count today when provided by `GET /api/board`; undefined when absent. */
  total?: number;
  /** Count of Sessions omitted by the server cap; 0 when absent. */
  omitted: number;
  /** True when the server truncated the feed response; false when absent. */
  truncated: boolean;
  /** Optional per-state omitted counts when provided by the server. */
  omittedByState?: BoardOmittedByState;
  /** Re-read `GET /api/board`. */
  refresh: () => Promise<void>;
}

const EMPTY_BOTS: BoardBot[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];

interface BoardSnapshot {
  bots: BoardBot[];
  sessions: BoardSession[];
  total?: number;
  omitted: number;
  truncated: boolean;
  omittedByState?: BoardOmittedByState;
}

interface BoardStoreState {
  serverEnabled: boolean | null;
  loading: boolean;
  bots: BoardBot[];
  sessions: BoardSession[];
  total?: number;
  omitted: number;
  truncated: boolean;
  omittedByState?: BoardOmittedByState;
}

interface BoardConsumer {
  active: boolean;
  api: object;
  onUpdate: (state: BoardStoreState) => void;
}

type ConnectWorkbenchEventsFn = ReturnType<typeof useApi>['connectWorkbenchEvents'];

const boardCache = createBoardSummaryCache<BoardSnapshot>();
const boardStores = new WeakMap<ConnectWorkbenchEventsFn, Map<string, BoardStore>>();

function peekBoardStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
): BoardStore | null {
  return boardStores.get(connectWorkbenchEvents)?.get(principal) ?? null;
}

class BoardStore {
  private readonly connectWorkbenchEvents: ConnectWorkbenchEventsFn;
  private readonly principal: string;
  private readonly consumers = new Set<BoardConsumer>();
  private readonly throttle: ReadThrottle;
  private cacheOwner: object;
  private state: BoardStoreState;
  private fetchGeneration = 0;
  private abortController: AbortController | null = null;
  private unsubscribeEvents: (() => void) | null = null;
  private unsubscribeLocalEnvelope: (() => void) | null = null;
  private visibilityListener: (() => void) | null = null;
  private started = false;
  private disposed = false;

  constructor(
    connectWorkbenchEvents: ConnectWorkbenchEventsFn,
    principal: string,
    api: object,
    initialCache: BoardSnapshot | null,
  ) {
    this.connectWorkbenchEvents = connectWorkbenchEvents;
    this.principal = principal;
    this.cacheOwner = api;
    this.state = {
      serverEnabled: initialCache ? true : null,
      loading: !initialCache,
      bots: initialCache?.bots ?? EMPTY_BOTS,
      sessions: initialCache?.sessions ?? EMPTY_SESSIONS,
      total: initialCache?.total,
      omitted: initialCache?.omitted ?? 0,
      truncated: initialCache?.truncated ?? false,
      omittedByState: initialCache?.omittedByState,
    };
    this.throttle = createReadThrottle({
      run: () => this.performFetch(),
      isActive: () => this.isActive(),
    });
  }

  getState(): BoardStoreState {
    return this.state;
  }

  attach(consumer: BoardConsumer): void {
    this.consumers.add(consumer);
    this.cacheOwner = consumer.api;
    if (!this.started) {
      this.started = true;
      this.subscribeVisibility();
      this.subscribeEvents();
      this.throttle.request('normal');
    } else {
      this.syncActive();
    }
  }

  detach(consumer: BoardConsumer): void {
    this.consumers.delete(consumer);
    if (this.consumers.size === 0) {
      this.dispose();
      const byPrincipal = boardStores.get(this.connectWorkbenchEvents);
      if (byPrincipal?.get(this.principal) === this) {
        byPrincipal.delete(this.principal);
      }
      return;
    }
    const nextConsumer = this.consumers.values().next().value;
    if (nextConsumer) this.cacheOwner = nextConsumer.api;
    this.syncActive();
  }

  syncActive(): void {
    if (this.state.serverEnabled === false) return;
    this.throttle.syncActive();
  }

  refresh(): Promise<void> {
    return this.throttle.runNow();
  }

  private isActive(): boolean {
    if (this.disposed || isDocumentHidden()) return false;
    for (const consumer of this.consumers) {
      if (consumer.active) return true;
    }
    return false;
  }

  private setState(partial: Partial<BoardStoreState>): void {
    this.state = { ...this.state, ...partial };
    for (const consumer of [...this.consumers]) {
      consumer.onUpdate(this.state);
    }
  }

  private subscribeVisibility(): void {
    if (typeof document === 'undefined' || this.visibilityListener) return;
    const handler = () => {
      this.syncActive();
    };
    this.visibilityListener = handler;
    document.addEventListener('visibilitychange', handler);
  }

  private unsubscribeVisibility(): void {
    if (typeof document !== 'undefined' && this.visibilityListener) {
      document.removeEventListener('visibilitychange', this.visibilityListener);
      this.visibilityListener = null;
    }
  }

  private subscribeEvents(): void {
    if (this.unsubscribeEvents || this.state.serverEnabled === false) return;
    const requestIfNotDisabled = (priority: ReadPriority) => {
      if (this.state.serverEnabled !== false) {
        this.throttle.request(priority);
      }
    };
    const requestNormal = () => requestIfNotDisabled('normal');
    const requestBypass = () => requestIfNotDisabled('bypass');

    this.unsubscribeEvents = this.connectWorkbenchEvents({
      ...streamConnectHandlers(this.throttle, () => this.state.serverEnabled !== false),
      onInboxSessionUpdated: requestNormal,
      onTurnStart: requestNormal,
      onTurnEnd: requestNormal,
      onSessionStatus: requestNormal,
      onSessionActivity: requestNormal,
      onRunsUpdated: requestNormal,
      onDefinitionsUpdated: requestNormal,
      onQueueUpdated: requestNormal,
      onBotsChanged: requestNormal,
      onAuthorizationChanged: () => {
        boardCache.write(this.cacheOwner, this.principal, null);
        this.fetchGeneration += 1;
        this.abortController?.abort();
        this.setState({
          serverEnabled: null,
          bots: EMPTY_BOTS,
          sessions: EMPTY_SESSIONS,
          total: undefined,
          omitted: 0,
          truncated: false,
          omittedByState: undefined,
        });
        this.throttle.request('bypass');
      },
    });
    this.unsubscribeLocalEnvelope = subscribeLocalEnvelopeMutation(requestBypass);
  }

  private disconnectEvents(): void {
    this.unsubscribeEvents?.();
    this.unsubscribeEvents = null;
    this.unsubscribeLocalEnvelope?.();
    this.unsubscribeLocalEnvelope = null;
  }

  private async performFetch(): Promise<boolean> {
    if (this.disposed) return true;
    const generation = ++this.fetchGeneration;
    const readEpoch = getLocalSnapshotEpoch();
    const controller = new AbortController();
    this.abortController = controller;
    if (this.state.serverEnabled === null && !this.state.loading) {
      this.setState({ loading: true });
    }
    try {
      const result = await boardFeedApi.get(controller.signal);
      if (this.disposed || this.fetchGeneration !== generation) return true;
      if (readEpoch !== getLocalSnapshotEpoch()) return true;
      if (!result.enabled) {
        boardCache.write(this.cacheOwner, this.principal, null);
        this.disconnectEvents();
        this.throttle.resetPending();
        this.setState({
          serverEnabled: false,
          loading: false,
          bots: EMPTY_BOTS,
          sessions: EMPTY_SESSIONS,
          total: undefined,
          omitted: 0,
          truncated: false,
          omittedByState: undefined,
        });
      } else {
        const snapshot: BoardSnapshot = {
          bots: result.bots,
          sessions: result.sessions,
          total: result.total,
          omitted: result.omitted ?? 0,
          truncated: result.truncated ?? false,
          omittedByState: result.omitted_by_state,
        };
        boardCache.write(this.cacheOwner, this.principal, snapshot, readEpoch);
        this.setState({
          serverEnabled: true,
          loading: false,
          ...snapshot,
        });
      }
      return true;
    } catch (error) {
      if (controller.signal.aborted || this.disposed) return true;
      // Preserve current snapshot on transient errors; never flip a known-on feature off.
      console.debug('[board] failed to fetch board feed', error);
      if (this.fetchGeneration === generation && this.state.loading) {
        this.setState({ loading: false });
      }
      return false;
    } finally {
      if (this.abortController === controller) {
        this.abortController = null;
      }
    }
  }

  private dispose(): void {
    this.disposed = true;
    this.throttle.dispose();
    this.abortController?.abort();
    this.abortController = null;
    this.disconnectEvents();
    this.unsubscribeVisibility();
  }
}

function acquireBoardStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
  api: object,
): BoardStore {
  let byPrincipal = boardStores.get(connectWorkbenchEvents);
  if (!byPrincipal) {
    byPrincipal = new Map();
    boardStores.set(connectWorkbenchEvents, byPrincipal);
  }
  let store = byPrincipal.get(principal);
  if (!store) {
    const initialCache = boardCache.read(api, principal);
    store = new BoardStore(connectWorkbenchEvents, principal, api, initialCache);
    byPrincipal.set(principal, store);
  }
  return store;
}

function initialBoardState(
  callerEnabled: boolean,
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
  api: object,
): BoardStoreState {
  if (!callerEnabled) {
    return {
      serverEnabled: null,
      loading: false,
      bots: EMPTY_BOTS,
      sessions: EMPTY_SESSIONS,
      total: undefined,
      omitted: 0,
      truncated: false,
      omittedByState: undefined,
    };
  }
  const existing = peekBoardStore(connectWorkbenchEvents, principal);
  if (existing) return existing.getState();
  const cached = boardCache.read(api, principal);
  return {
    serverEnabled: cached ? true : null,
    loading: !cached,
    bots: cached?.bots ?? EMPTY_BOTS,
    sessions: cached?.sessions ?? EMPTY_SESSIONS,
    total: cached?.total,
    omitted: cached?.omitted ?? 0,
    truncated: cached?.truncated ?? false,
    omittedByState: cached?.omittedByState,
  };
}

export function useBoard(options: UseBoardOptions = {}): UseBoardResult {
  const whiteboardEnabled = useWhiteboardEnabled();
  const callerEnabled = options.enabled ?? whiteboardEnabled;
  const routeSurfaceActive = useRouteSurfaceActive();
  const api = useApi();
  const { connectWorkbenchEvents } = api;
  const principal = useInstanceAuthorization().readerPrincipal ?? '__default__';

  const apiRef = useLatestRef<object>(api);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);

  const [storeState, setStoreState] = useState<BoardStoreState>(() =>
    initialBoardState(callerEnabled, connectWorkbenchEvents, principal, api),
  );

  const storeRef = useRef<BoardStore | null>(null);
  const consumerRef = useRef<BoardConsumer | null>(null);

  useEffect(() => {
    if (!callerEnabled) {
      storeRef.current = null;
      consumerRef.current = null;
      return;
    }

    const store = acquireBoardStore(connectWorkbenchEvents, principal, apiRef.current);
    const consumer: BoardConsumer = {
      active: routeSurfaceActiveRef.current,
      api: apiRef.current,
      onUpdate: (nextState) => {
        setStoreState(nextState);
      },
    };
    storeRef.current = store;
    consumerRef.current = consumer;
    store.attach(consumer);
    setStoreState(store.getState());

    return () => {
      store.detach(consumer);
      if (storeRef.current === store) storeRef.current = null;
      if (consumerRef.current === consumer) consumerRef.current = null;
    };
  }, [callerEnabled, connectWorkbenchEvents, principal]);

  useEffect(() => {
    const consumer = consumerRef.current;
    const store = storeRef.current;
    if (!consumer || !store) return;
    consumer.active = routeSurfaceActive;
    store.syncActive();
  }, [routeSurfaceActive]);

  const refresh = useCallback(async () => {
    if (!callerEnabled || !storeRef.current) return;
    await storeRef.current.refresh();
  }, [callerEnabled]);

  const isEnabled = callerEnabled && storeState.serverEnabled === true;

  return {
    enabled: isEnabled,
    loading: callerEnabled ? storeState.loading : false,
    bots: isEnabled ? storeState.bots : EMPTY_BOTS,
    sessions: isEnabled ? storeState.sessions : EMPTY_SESSIONS,
    total: isEnabled ? storeState.total : undefined,
    omitted: isEnabled ? storeState.omitted : 0,
    truncated: isEnabled ? storeState.truncated : false,
    omittedByState: isEnabled ? storeState.omittedByState : undefined,
    refresh,
  };
}
