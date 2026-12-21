import { useCallback, useEffect, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { getLocalSnapshotEpoch } from '@/lib/localSnapshots';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import {
  sessionDispatchesApi,
  type BoardPhase,
  type SessionDispatchRow,
  type SessionDispatchSelf,
} from './boardFeed';
import { DEFAULT_QUIET_FOLD } from './deriveBoard';
import { subscribeLocalEnvelopeMutation } from './envelopesApi';
import {
  createReadThrottle,
  isDocumentHidden,
  type ReadPriority,
  type ReadThrottle,
} from './readThrottle';
import { createBoardSummaryCache } from './summaryCache';
import { useWhiteboardEnabled } from './useWhiteboardEnabled';

/** Hard cap on DOM dot spans rendered inside a 64 px row preview (at most 10 dots fill 64 px + fade). */
export const MAX_ROW_DOTS_RENDERED = 10;

const DISPATCH_PHASE_ORDER: Record<BoardPhase, number> = {
  stuck: 0,
  go: 1,
  wait: 2,
  done: 3,
};

export interface OrderedDispatches {
  unfinished: SessionDispatchRow[];
  shownFinished: SessionDispatchRow[];
  allFinished: SessionDispatchRow[];
  /** Extra finished rows available locally in `rows` beyond the fold cap (unfoldable in place). */
  localOverflow: number;
  /** Total hidden finished count shown in 「还有 N」 (`localOverflow + finishedMore`). */
  totalOverflow: number;
}

/**
 * Orders dispatched Sessions as ruled: stuck, working, waiting (stopped for the reader first),
 * then finished (preserving server newest-first order), and folds finished rows at `fold` (default 5).
 */
export function orderAndFoldDispatches(
  rows: readonly SessionDispatchRow[],
  finishedMore: number,
  fold: number = DEFAULT_QUIET_FOLD,
): OrderedDispatches {
  const ordered = rows
    .map((row, index) => ({ row, index }))
    .sort(
      (a, b) =>
        DISPATCH_PHASE_ORDER[a.row.state] - DISPATCH_PHASE_ORDER[b.row.state] ||
        Number(b.row.blocked) - Number(a.row.blocked) ||
        a.index - b.index,
    )
    .map(({ row }) => row);

  const unfinished: SessionDispatchRow[] = [];
  const allFinished: SessionDispatchRow[] = [];
  for (const row of ordered) {
    if (row.state === 'done') allFinished.push(row);
    else unfinished.push(row);
  }

  const cap = Math.max(0, Math.floor(fold));
  const shownFinished = allFinished.slice(0, cap);
  const localOverflow = Math.max(0, allFinished.length - shownFinished.length);
  const serverMore = Math.max(0, Math.floor(finishedMore));

  return {
    unfinished,
    shownFinished,
    allFinished,
    localOverflow,
    totalOverflow: localOverflow + serverMore,
  };
}

export interface UseSessionDispatchesOptions {
  /** Overrides `useWhiteboardEnabled()`. When false (or `sessionId` is null), stays completely inert (no fetch, no SSE). */
  enabled?: boolean;
}

export interface UseSessionDispatchesResult {
  /** True only when the route responded with dispatches; false when closed, 404/403, or `{ enabled: false }`. */
  available: boolean;
  loading: boolean;
  /** Optional live snapshot of the queried Session itself (null when omitted by server). */
  self: SessionDispatchSelf | null;
  /** The Session's own self-description line from the dispatches route (null when absent). */
  line: string | null;
  rows: SessionDispatchRow[];
  finishedMore: number;
  truncated: boolean;
  /** Re-read `GET /api/board/sessions/<sessionId>/dispatches`. */
  refresh: () => Promise<void>;
}

const EMPTY_ROWS: SessionDispatchRow[] = [];

interface DispatchesSnapshot {
  self: SessionDispatchSelf | null;
  line: string | null;
  rows: SessionDispatchRow[];
  finishedMore: number;
  truncated: boolean;
}

interface DispatchesStoreState {
  /** `null` = unchecked, `true` = available, `false` = unavailable (404/403/enabled:false). */
  available: boolean | null;
  loading: boolean;
  self: SessionDispatchSelf | null;
  line: string | null;
  rows: SessionDispatchRow[];
  finishedMore: number;
  truncated: boolean;
}

const IDLE_STATE: DispatchesStoreState = {
  available: null,
  loading: false,
  self: null,
  line: null,
  rows: EMPTY_ROWS,
  finishedMore: 0,
  truncated: false,
};

interface DispatchesConsumer {
  active: boolean;
  api: object;
  onUpdate: (state: DispatchesStoreState) => void;
}

type ConnectWorkbenchEventsFn = ReturnType<typeof useApi>['connectWorkbenchEvents'];

const dispatchesCache = createBoardSummaryCache<DispatchesSnapshot>();
const dispatchesStores = new WeakMap<ConnectWorkbenchEventsFn, Map<string, SessionDispatchesStore>>();

function makeStoreKey(principal: string, sessionId: string): string {
  return `${principal}\0${sessionId}`;
}

function peekDispatchesStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  storeKey: string,
): SessionDispatchesStore | null {
  return dispatchesStores.get(connectWorkbenchEvents)?.get(storeKey) ?? null;
}

class SessionDispatchesStore {
  private readonly connectWorkbenchEvents: ConnectWorkbenchEventsFn;
  private readonly storeKey: string;
  private readonly sessionId: string;
  private readonly consumers = new Set<DispatchesConsumer>();
  private readonly throttle: ReadThrottle;
  private cacheOwner: object;
  private state: DispatchesStoreState;
  private fetchGeneration = 0;
  private abortController: AbortController | null = null;
  private unsubscribeEvents: (() => void) | null = null;
  private unsubscribeLocalEnvelope: (() => void) | null = null;
  private visibilityListener: (() => void) | null = null;
  private started = false;
  private disposed = false;

  constructor(
    connectWorkbenchEvents: ConnectWorkbenchEventsFn,
    storeKey: string,
    sessionId: string,
    api: object,
    initialCache: DispatchesSnapshot | null,
  ) {
    this.connectWorkbenchEvents = connectWorkbenchEvents;
    this.storeKey = storeKey;
    this.sessionId = sessionId;
    this.cacheOwner = api;
    this.state = {
      available: initialCache ? true : null,
      loading: !initialCache,
      self: initialCache?.self ?? null,
      line: initialCache?.line ?? null,
      rows: initialCache?.rows ?? EMPTY_ROWS,
      finishedMore: initialCache?.finishedMore ?? 0,
      truncated: initialCache?.truncated ?? false,
    };
    this.throttle = createReadThrottle({
      run: () => this.performFetch(),
      isActive: () => this.isActive(),
    });
  }

  getState(): DispatchesStoreState {
    return this.state;
  }

  attach(consumer: DispatchesConsumer): void {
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

  detach(consumer: DispatchesConsumer): void {
    this.consumers.delete(consumer);
    if (this.consumers.size === 0) {
      this.dispose();
      const byKey = dispatchesStores.get(this.connectWorkbenchEvents);
      if (byKey?.get(this.storeKey) === this) {
        byKey.delete(this.storeKey);
      }
      return;
    }
    const nextConsumer = this.consumers.values().next().value;
    if (nextConsumer) this.cacheOwner = nextConsumer.api;
    this.syncActive();
  }

  syncActive(): void {
    if (this.state.available === false) return;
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

  private setState(partial: Partial<DispatchesStoreState>): void {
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
    if (this.unsubscribeEvents || this.state.available === false) return;
    const requestIfAvailable = (priority: ReadPriority) => {
      if (this.state.available !== false) {
        this.throttle.request(priority);
      }
    };
    const requestNormal = () => requestIfAvailable('normal');
    const requestBypass = () => requestIfAvailable('bypass');

    this.unsubscribeEvents = this.connectWorkbenchEvents({
      onConnected: requestBypass,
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
        dispatchesCache.write(this.cacheOwner, this.storeKey, null);
        this.fetchGeneration += 1;
        this.abortController?.abort();
        this.setState({
          available: null,
          self: null,
          line: null,
          rows: EMPTY_ROWS,
          finishedMore: 0,
          truncated: false,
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

  private async performFetch(): Promise<void> {
    if (this.disposed) return;
    const generation = ++this.fetchGeneration;
    const readEpoch = getLocalSnapshotEpoch();
    const controller = new AbortController();
    this.abortController = controller;
    if (this.state.available === null && !this.state.loading) {
      this.setState({ loading: true });
    }
    try {
      const result = await sessionDispatchesApi.get(this.sessionId, controller.signal);
      if (this.disposed || this.fetchGeneration !== generation) return;
      if (readEpoch !== getLocalSnapshotEpoch()) return;
      if (!result.available) {
        dispatchesCache.write(this.cacheOwner, this.storeKey, null);
        this.disconnectEvents();
        this.throttle.resetPending();
        this.setState({
          available: false,
          loading: false,
          self: null,
          line: null,
          rows: EMPTY_ROWS,
          finishedMore: 0,
          truncated: false,
        });
      } else {
        const snapshot: DispatchesSnapshot = {
          self: result.self,
          line: result.line,
          rows: result.rows,
          finishedMore: result.finished_more,
          truncated: result.truncated,
        };
        dispatchesCache.write(this.cacheOwner, this.storeKey, snapshot, readEpoch);
        this.setState({
          available: true,
          loading: false,
          self: snapshot.self,
          line: snapshot.line,
          rows: snapshot.rows,
          finishedMore: snapshot.finishedMore,
          truncated: snapshot.truncated,
        });
      }
    } catch (error) {
      if (controller.signal.aborted || this.disposed) return;
      // Preserve last snapshot on transient errors; never wipe a known list.
      console.debug('[board] failed to fetch session dispatches', error);
      if (this.fetchGeneration === generation && this.state.loading) {
        this.setState({ loading: false });
      }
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

function acquireDispatchesStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  storeKey: string,
  sessionId: string,
  api: object,
): SessionDispatchesStore {
  let byKey = dispatchesStores.get(connectWorkbenchEvents);
  if (!byKey) {
    byKey = new Map();
    dispatchesStores.set(connectWorkbenchEvents, byKey);
  }
  let store = byKey.get(storeKey);
  if (!store) {
    const initialCache = dispatchesCache.read(api, storeKey);
    store = new SessionDispatchesStore(
      connectWorkbenchEvents,
      storeKey,
      sessionId,
      api,
      initialCache,
    );
    byKey.set(storeKey, store);
  }
  return store;
}

function initialDispatchesState(
  active: boolean,
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  storeKey: string | null,
  api: object,
): DispatchesStoreState {
  if (!active || !storeKey) return IDLE_STATE;
  const existing = peekDispatchesStore(connectWorkbenchEvents, storeKey);
  if (existing) return existing.getState();
  const cached = dispatchesCache.read(api, storeKey);
  return {
    available: cached ? true : null,
    loading: !cached,
    self: cached?.self ?? null,
    line: cached?.line ?? null,
    rows: cached?.rows ?? EMPTY_ROWS,
    finishedMore: cached?.finishedMore ?? 0,
    truncated: cached?.truncated ?? false,
  };
}

/**
 * Reads `GET /api/board/sessions/<sessionId>/dispatches` while the panel is open (`sessionId` non-null)
 * and keeps it fresh on SSE events through the shared C10 read throttle (zero polling loop,
 * zero reads when closed or hidden/inactive).
 */
export function useSessionDispatches(
  sessionId: string | null | undefined,
  options: UseSessionDispatchesOptions = {},
): UseSessionDispatchesResult {
  const whiteboardEnabled = useWhiteboardEnabled();
  const normalizedId = typeof sessionId === 'string' && sessionId.trim().length > 0 ? sessionId.trim() : null;
  const active = (options.enabled ?? whiteboardEnabled) && normalizedId !== null;
  const routeSurfaceActive = useRouteSurfaceActive();
  const api = useApi();
  const { connectWorkbenchEvents } = api;
  const principal = useInstanceAuthorization().readerPrincipal ?? '__default__';
  const storeKey = active && normalizedId ? makeStoreKey(principal, normalizedId) : null;

  const apiRef = useLatestRef<object>(api);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);

  const [entry, setEntry] = useState<{ key: string | null; state: DispatchesStoreState }>(() => ({
    key: storeKey,
    state: initialDispatchesState(active, connectWorkbenchEvents, storeKey, api),
  }));

  const storeRef = useRef<SessionDispatchesStore | null>(null);
  const consumerRef = useRef<DispatchesConsumer | null>(null);

  useEffect(() => {
    if (!active || !normalizedId || !storeKey) {
      storeRef.current = null;
      consumerRef.current = null;
      return;
    }

    const store = acquireDispatchesStore(
      connectWorkbenchEvents,
      storeKey,
      normalizedId,
      apiRef.current,
    );
    const consumer: DispatchesConsumer = {
      active: routeSurfaceActiveRef.current,
      api: apiRef.current,
      onUpdate: (nextState) => {
        setEntry({ key: storeKey, state: nextState });
      },
    };
    storeRef.current = store;
    consumerRef.current = consumer;
    store.attach(consumer);
    setEntry({ key: storeKey, state: store.getState() });

    return () => {
      store.detach(consumer);
      if (storeRef.current === store) storeRef.current = null;
      if (consumerRef.current === consumer) consumerRef.current = null;
    };
  }, [active, connectWorkbenchEvents, normalizedId, storeKey]);

  useEffect(() => {
    const consumer = consumerRef.current;
    const store = storeRef.current;
    if (!consumer || !store) return;
    consumer.active = routeSurfaceActive;
    store.syncActive();
  }, [routeSurfaceActive]);

  const refresh = useCallback(async () => {
    if (!active || !storeRef.current) return;
    await storeRef.current.refresh();
  }, [active]);

  const currentState =
    !active || !storeKey
      ? IDLE_STATE
      : entry.key === storeKey
        ? entry.state
        : initialDispatchesState(active, connectWorkbenchEvents, storeKey, api);

  const isAvailable = active && currentState.available === true;

  return {
    available: isAvailable,
    loading: active ? currentState.loading : false,
    self: isAvailable ? currentState.self : null,
    line: isAvailable ? currentState.line : null,
    rows: isAvailable ? currentState.rows : EMPTY_ROWS,
    finishedMore: isAvailable ? currentState.finishedMore : 0,
    truncated: isAvailable ? currentState.truncated : false,
    refresh,
  };
}
