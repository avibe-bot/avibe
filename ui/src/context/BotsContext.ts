import { createContext, use, useCallback, useContext, useEffect, useLayoutEffect, useState, useSyncExternalStore } from 'react';

import type { Bot, BotLimit } from '../lib/bots';

/** What the shared add/edit dialog opens on (see `BotProfileDialog`). */
export type BotProfileRequest =
  | { kind: 'create'; tab?: 'new' | 'agent'; agentName?: string }
  | { kind: 'edit'; handle: string };

export type BotRuntimeStatus = 'idle' | 'running' | 'failed';

// The instance's visible Bots (docs/plans/bots.md D1, D5) and the live state
// the avatar strip draws from. `BotsProvider.tsx` splits the readable roster
// (everyone who can read the instance) from owner-only management state; this
// module is the component-free handle consumers import.
export interface BotsState {
  /** Readable Bot roster is enabled for this reader (`can_read_instance`). */
  enabled: boolean;
  /** Owner-only Bot management (add, edit profile, remove, reset, hide details, limit). */
  canManage: boolean;
  /** In display order, the server's (docs/plans/bots.md D13): the main Bot first, then by
   *  when the user last wrote to each. While a list is held (`holdOrder`) it keeps the order
   *  it had, with every Bot's latest details. */
  bots: Bot[];
  /** The first read has answered (successfully or not). */
  loaded: boolean;
  /** The server has returned a list: a failed read is not "no Bots". */
  listed: boolean;
  mainBot: Bot | null;
  /** The places for custom Bots, from the same read as `bots` (docs/plans/bots.md D12): a new
   *  object on every read, so a reader can tell a later read from the one it acted on. */
  limit: BotLimit | null;
  /** Every place is taken: the sidebar strip and the phone's Bot sheet drop Add, the
   *  Agents page shows its add actions disabled with the reason, and the add dialog
   *  says it instead of adding. */
  atLimit: boolean;
  /** Each Bot Session's agent status; a Session not yet read is absent. */
  statusBySession: Record<string, BotRuntimeStatus>;
  botForSession: (sessionId: string | null | undefined) => Bot | undefined;
  botForAgent: (agentName: string | null | undefined) => Bot | undefined;
  botForHandle: (handle: string | null | undefined) => Bot | undefined;
  /** The name a Bot goes by, with the main Bot's localized default. */
  displayName: (bot: Bot) => string;
  /** Call after this page writes a Bot or a Bot's Agent. Every such write
   *  publishes `bots.changed` once it commits, and that event is the one refetch;
   *  only while the event stream is not live does this read the list itself. */
  afterWrite: () => Promise<void>;
  /** Keep the current order until the returned release is called, for a list under the
   *  user's hand: a Bot does not move while the pointer is on the strip, a card or menu is
   *  open over it, or a pick is in progress. Holds nest; the order moves once the last is
   *  released. */
  holdOrder: () => () => void;
  /** Turn a Bot's "Hide details" on or off, optimistically; resolves false when
   *  the server refused it. Every device follows through `bots.changed`. */
  setHideDetails: (handle: string, hideDetails: boolean) => Promise<boolean>;
  /** Open the one add/edit dialog: the strip's Add slot, a Bot's Edit profile, and
   *  the Agents page's "Set as Bot" all land here. */
  openProfile: (request: BotProfileRequest) => void;
  /** What the dialog is open on, if anything. The shell mounts the dialog under
   *  its route-activity boundary, so Settings opening over it suspends it. */
  profileRequest: BotProfileRequest | null;
  closeProfile: () => void;
}

const EMPTY: BotsState = {
  enabled: false,
  canManage: false,
  bots: [],
  loaded: false,
  listed: false,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: () => undefined,
  botForAgent: () => undefined,
  botForHandle: () => undefined,
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

export const BotsContext = createContext<BotsState>(EMPTY);

export const BotStatusContext = createContext<Record<string, BotRuntimeStatus> | null>(null);

export interface BotsTrackedStore {
  getSnapshot: () => BotsState;
  subscribe: (listener: () => void) => () => void;
  getSessionStatus: (sessionId: string) => BotRuntimeStatus | undefined;
  subscribeSessionStatus: (sessionId: string, listener: () => void) => () => void;
  update: (next: BotsState) => void;
}

export function createBotsTrackedStore(initial: BotsState): BotsTrackedStore {
  let current = initial;
  const listeners = new Set<() => void>();
  const sessionListeners = new Map<string, Set<() => void>>();

  return {
    getSnapshot: () => current,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSessionStatus: (sessionId) => current.statusBySession[sessionId],
    subscribeSessionStatus: (sessionId, listener) => {
      let set = sessionListeners.get(sessionId);
      if (!set) {
        set = new Set();
        sessionListeners.set(sessionId, set);
      }
      set.add(listener);
      return () => {
        const currentSet = sessionListeners.get(sessionId);
        if (!currentSet) return;
        currentSet.delete(listener);
        if (currentSet.size === 0) sessionListeners.delete(sessionId);
      };
    },
    update: (next) => {
      const prev = current;
      if (Object.is(prev, next)) return;
      current = next;
      for (const listener of Array.from(listeners)) {
        listener();
      }
      if (prev.statusBySession !== next.statusBySession && sessionListeners.size > 0) {
        for (const [sessionId, set] of Array.from(sessionListeners.entries())) {
          if (prev.statusBySession[sessionId] !== next.statusBySession[sessionId]) {
            for (const listener of Array.from(set)) {
              listener();
            }
          }
        }
      }
    },
  };
}

export const BotsStoreContext = createContext<BotsTrackedStore | null>(null);

interface TrackedBotsRenderPass {
  proxy: BotsState;
  finish: () => { snapshot: BotsState; accessed: ReadonlySet<PropertyKey> };
}

function createTrackedBotsRenderPass(store: BotsTrackedStore): TrackedBotsRenderPass {
  const snapshot = store.getSnapshot();
  const accessed = new Set<PropertyKey>();
  let recording = true;

  const proxy = new Proxy(snapshot, {
    get(_target, prop, receiver) {
      if (recording) {
        accessed.add(prop);
        return Reflect.get(snapshot, prop, receiver);
      }
      // Post-commit reads (event handlers, effects, test probes) always observe
      // the live snapshot without mutating the render subscription set.
      return Reflect.get(store.getSnapshot(), prop, receiver);
    },
    has(_target, prop) {
      return Reflect.has(recording ? snapshot : store.getSnapshot(), prop);
    },
    ownKeys() {
      return Reflect.ownKeys(recording ? snapshot : store.getSnapshot());
    },
    getOwnPropertyDescriptor(_target, prop) {
      return Reflect.getOwnPropertyDescriptor(recording ? snapshot : store.getSnapshot(), prop);
    },
  });

  return {
    proxy,
    finish: () => {
      recording = false;
      return { snapshot, accessed };
    },
  };
}

interface TrackedBotsReader {
  store: BotsTrackedStore;
  subscribe: (onStoreChange: () => void) => () => void;
  getVersion: () => number;
  commitRender: (pass: TrackedBotsRenderPass) => void;
}

const NOOP_SUBSCRIBE = () => () => undefined;
const ZERO_VERSION = () => 0;

function hasTrackedBotsDiff(
  fromSnapshot: BotsState,
  toSnapshot: BotsState,
  keys: ReadonlySet<PropertyKey>,
): boolean {
  if (Object.is(fromSnapshot, toSnapshot)) return false;
  for (const key of keys) {
    if (!Object.is(Reflect.get(fromSnapshot, key), Reflect.get(toSnapshot, key))) {
      return true;
    }
  }
  return false;
}

function createTrackedBotsReader(store: BotsTrackedStore): TrackedBotsReader {
  let committedSnapshot = store.getSnapshot();
  let committedKeys: ReadonlySet<PropertyKey> = new Set();
  let lastChecked = committedSnapshot;
  let version = 0;
  let notifyStoreChange: (() => void) | null = null;

  const getVersion = (): number => {
    const latest = store.getSnapshot();
    if (!Object.is(lastChecked, latest)) {
      lastChecked = latest;
      if (hasTrackedBotsDiff(committedSnapshot, latest, committedKeys)) {
        version += 1;
      }
    }
    return version;
  };

  const subscribe = (onStoreChange: () => void): (() => void) => {
    notifyStoreChange = onStoreChange;
    const unsubscribe = store.subscribe(() => {
      const before = version;
      if (getVersion() !== before) {
        onStoreChange();
      }
    });
    return () => {
      if (notifyStoreChange === onStoreChange) notifyStoreChange = null;
      unsubscribe();
    };
  };

  const commitRender = (pass: TrackedBotsRenderPass): void => {
    const { snapshot, accessed } = pass.finish();
    committedSnapshot = snapshot;
    committedKeys = accessed;
    const latest = store.getSnapshot();
    lastChecked = latest;
    if (hasTrackedBotsDiff(snapshot, latest, accessed)) {
      version += 1;
      notifyStoreChange?.();
    }
  };

  return { store, subscribe, getVersion, commitRender };
}

function useTrackedBotsStore(store: BotsTrackedStore | null): BotsState | null {
  const [reader, setReader] = useState<TrackedBotsReader | null>(() =>
    store ? createTrackedBotsReader(store) : null,
  );
  const activeReader =
    store === null
      ? null
      : reader && reader.store === store
        ? reader
        : createTrackedBotsReader(store);
  if (activeReader !== reader) {
    setReader(activeReader);
  }
  useSyncExternalStore(
    activeReader ? activeReader.subscribe : NOOP_SUBSCRIBE,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
  );

  // Per-render tracking pass pinned to this render's snapshot: aborted React 19
  // concurrent renders are discarded without touching `activeReader`, and keys
  // no longer read by a conditional branch are dropped on commit.
  const renderPass = store ? createTrackedBotsRenderPass(store) : null;

  useLayoutEffect(() => {
    if (!activeReader || !renderPass) return;
    activeReader.commitRender(renderPass);
  });

  return renderPass ? renderPass.proxy : null;
}

/** The instance's visible Bots. Outside a `BotsProvider` (a Show Page, a test harness) this is
 *  the empty state, so a surface that merely decorates with Bot identity — a
 *  mention chip, an Inbox row — degrades to its plain rendering.
 *
 *  Inside `BotsProvider`, property reads are tracked so consumers that only read
 *  roster/metadata (`bots`, `botForSession`, `displayName`, etc.) do not re-render
 *  when volatile `statusBySession` entries flip between idle and running. */
export const useBots = (): BotsState => {
  const store = useContext(BotsStoreContext);
  const tracked = useTrackedBotsStore(store);
  if (tracked) return tracked;
  return use(BotsContext);
};

/** Volatile Bot runtime statuses keyed by session id (`statusBySession`). */
export const useBotStatus = (): Record<string, BotRuntimeStatus> => {
  const statusMap = useContext(BotStatusContext);
  if (statusMap) return statusMap;
  return use(BotsContext).statusBySession;
};

/** Fine-grained subscription to a single Bot Session's runtime status. */
export const useBotSessionStatus = (sessionId: string | null | undefined): BotRuntimeStatus | undefined => {
  const store = useContext(BotsStoreContext);
  const subscribe = useCallback(
    (onStoreChange: () => void) => {
      if (!store || !sessionId) return () => undefined;
      return store.subscribeSessionStatus(sessionId, onStoreChange);
    },
    [store, sessionId],
  );
  const getSnapshot = useCallback(
    () => (store && sessionId ? store.getSessionStatus(sessionId) : undefined),
    [store, sessionId],
  );
  const status = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  if (store) return status;
  const fallback = use(BotsContext);
  return sessionId ? fallback.statusBySession[sessionId] : undefined;
};

/** Keep the Bots' order while `active` is true (`BotsState.holdOrder`). */
export function useBotOrderHold(active: boolean): void {
  const { holdOrder } = useBots();
  useEffect(() => (active ? holdOrder() : undefined), [active, holdOrder]);
}
