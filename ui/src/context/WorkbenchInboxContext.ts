import { createContext, use, useCallback, useContext, useEffect, useLayoutEffect, useState, useSyncExternalStore } from 'react';

import type { InboxSession } from './ApiContext';
import type { UnreadByCategory } from '../lib/notificationPreferences';

// The Inbox state contract and the context handle every consumer reads.
// `WorkbenchInboxProvider.tsx` owns the feed, the SSE subscription and the
// writes; keeping the handle in its own component-free module lets the provider
// hot-reload on its own.

/** Where the feed's live read stands for the current window: still owed its first
 *  answer, answered, or failed with no answer yet (nothing to show but a retry).
 *  A window dropped for a change of reader starts over at `pending`. */
export type InboxFeedStatus = 'pending' | 'loaded' | 'failed';

export interface InboxState {
  /** Per-session ("Slack-like") feed: one card per conversation, newest
   *  activity first. Driven by realtime ``inbox.session.updated`` upserts. */
  inboxSessions: InboxSession[];
  /** Pagination-independent per-session unread counts — the sidebar badges
   *  each session row from this (a session with unread may sit past the first
   *  inbox page, so the feed array alone isn't a complete source). */
  unreadBySession: Record<string, number>;
  /** A whole-account unread snapshot has applied. Missing means unknown. */
  unreadLoaded?: boolean;
  /** Sum of ``unreadBySession`` — the Inbox nav badge. */
  totalUnread: number;
  /** Number of sessions with ≥1 unread reply — the header "N unread" count. */
  unreadSessions: number;
  /** ``totalUnread`` split into Bot conversations and ordinary Sessions. */
  unreadByCategory: UnreadByCategory;
  /** The aggregate badge: unread in categories whose notifications are on
   *  (docs/plans/workbench-refinements.md §1). The sidebar icon, the app icon and
   *  the tab favicon all show this; with every switch on it is ``totalUnread``. */
  badgeTotal: number;
  /** Keyset cursor for "load more"; null when the feed is fully loaded. */
  nextCursor: string | null;
  /** The feed's live read for this window; see `InboxFeedStatus`. */
  feedStatus: InboxFeedStatus;
  loading: boolean;
  /** A "Load more" is under way: from the click until a page shows the reader
   *  something, the feed ends, or a bounded number of pages showed nothing. */
  loadingMore: boolean;
  refresh: () => Promise<void>;
  /** Read further pages until one brings a row ``goal`` shows (any row, or an
   *  unread conversation for the Unread tab), the feed ends, or a bounded number
   *  of pages brought none. */
  loadMore: (goal?: InboxLoadMoreGoal) => Promise<void>;
  /** Resolves true when the server applied the read, false when it did not
   *  (errors are not raised: clearing unread is best-effort). */
  markRead: (sessionId: string, untilMessageId?: string) => Promise<boolean>;
  /** Refcounted activation for the FEED (see ``useConsumerActivation``). The
   *  unread map is unconditional — it badges the favicon and the app icon on
   *  every route — but ``inboxSessions`` is only rendered by the sidebar and the
   *  Inbox page, so the paged read waits for one of them. Consumers get this for
   *  free from ``useWorkbenchInbox``. */
  activateFeed: () => () => void;
}

/** What a "Load more" looks for: any row (the All tab), or an unread conversation
 *  (the Unread tab, which shows nothing else). */
export type InboxLoadMoreGoal = 'any' | 'unread';

/** Write / lifecycle callbacks for the Inbox — stable references that do not
 *  change on unread or feed updates. */
export interface WorkbenchInboxActions {
  refresh: () => Promise<void>;
  loadMore: (goal?: InboxLoadMoreGoal) => Promise<void>;
  markRead: (sessionId: string, untilMessageId?: string) => Promise<boolean>;
  activateFeed: () => () => void;
}

/** Aggregate badge counts + stable actions (excludes `inboxSessions`,
 *  `unreadBySession`, pagination cursors, and loading flags). */
export interface WorkbenchInboxBadge extends WorkbenchInboxActions {
  unreadLoaded?: boolean;
  totalUnread: number;
  unreadSessions: number;
  unreadByCategory: UnreadByCategory;
  badgeTotal: number;
}

export const WorkbenchInboxContext = createContext<InboxState | undefined>(undefined);
export const WorkbenchInboxFeedContext = createContext<InboxState | undefined>(undefined);
export const WorkbenchInboxActionsContext = createContext<WorkbenchInboxActions | undefined>(undefined);
export const WorkbenchInboxBadgeContext = createContext<WorkbenchInboxBadge | undefined>(undefined);

export interface WorkbenchInboxTrackedStore {
  getSnapshot: () => InboxState;
  subscribe: (listener: () => void) => () => void;
  getSessionUnread: (sessionId: string) => number;
  subscribeSessionUnread: (sessionId: string, listener: () => void) => () => void;
  update: (next: InboxState) => void;
}

const INITIAL_INBOX_STATE: InboxState = {
  inboxSessions: [],
  unreadBySession: {},
  unreadLoaded: false,
  totalUnread: 0,
  unreadSessions: 0,
  unreadByCategory: { bot: 0, session: 0 },
  badgeTotal: 0,
  nextCursor: null,
  feedStatus: 'pending',
  loading: false,
  loadingMore: false,
  refresh: async () => undefined,
  loadMore: async () => undefined,
  markRead: async () => false,
  activateFeed: () => () => undefined,
};

export function createWorkbenchInboxTrackedStore(
  initial?: Partial<InboxState>,
): WorkbenchInboxTrackedStore {
  let current: InboxState = initial ? { ...INITIAL_INBOX_STATE, ...initial } : INITIAL_INBOX_STATE;
  const listeners = new Set<() => void>();
  const sessionUnreadListeners = new Map<string, Set<() => void>>();

  return {
    getSnapshot: () => current,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSessionUnread: (sessionId) => current.unreadBySession[sessionId] ?? 0,
    subscribeSessionUnread: (sessionId, listener) => {
      let set = sessionUnreadListeners.get(sessionId);
      if (!set) {
        set = new Set();
        sessionUnreadListeners.set(sessionId, set);
      }
      set.add(listener);
      return () => {
        const currentSet = sessionUnreadListeners.get(sessionId);
        if (!currentSet) return;
        currentSet.delete(listener);
        if (currentSet.size === 0) sessionUnreadListeners.delete(sessionId);
      };
    },
    update: (next) => {
      const prev = current;
      if (Object.is(prev, next)) return;
      current = next;
      for (const listener of Array.from(listeners)) {
        listener();
      }
      if (prev.unreadBySession !== next.unreadBySession && sessionUnreadListeners.size > 0) {
        for (const [sessionId, set] of Array.from(sessionUnreadListeners.entries())) {
          const prevCount = prev.unreadBySession[sessionId] ?? 0;
          const nextCount = next.unreadBySession[sessionId] ?? 0;
          if (prevCount !== nextCount) {
            for (const listener of Array.from(set)) {
              listener();
            }
          }
        }
      }
    },
  };
}

export const WorkbenchInboxStoreContext = createContext<WorkbenchInboxTrackedStore | null>(null);

const ACTION_KEYS = new Set<PropertyKey>(['refresh', 'loadMore', 'markRead', 'activateFeed']);

interface TrackedInboxRenderPass {
  proxy: InboxState;
  finish: () => { snapshot: InboxState; accessed: ReadonlySet<PropertyKey> };
}

function createTrackedInboxRenderPass(
  store: WorkbenchInboxTrackedStore,
  actions: WorkbenchInboxActions | undefined,
): TrackedInboxRenderPass {
  const snapshot = store.getSnapshot();
  const accessed = new Set<PropertyKey>();
  let recording = true;

  const proxy = new Proxy(snapshot, {
    get(_target, prop, receiver) {
      // Action callbacks come straight from WorkbenchInboxActionsContext so
      // Render 1 and child mount effects immediately see the real handlers
      // rather than initial placeholder stubs.
      if (actions && ACTION_KEYS.has(prop)) {
        return Reflect.get(actions, prop, receiver);
      }
      if (recording) {
        accessed.add(prop);
        return Reflect.get(snapshot, prop, receiver);
      }
      // Post-commit reads (event handlers, effects, test probes) always read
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

interface TrackedInboxReader {
  store: WorkbenchInboxTrackedStore;
  subscribe: (onStoreChange: () => void) => () => void;
  getVersion: () => number;
  commitRender: (pass: TrackedInboxRenderPass) => void;
}

const NOOP_SUBSCRIBE = () => () => undefined;
const ZERO_VERSION = () => 0;

function hasTrackedInboxDiff(
  fromSnapshot: InboxState,
  toSnapshot: InboxState,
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

function createTrackedInboxReader(store: WorkbenchInboxTrackedStore): TrackedInboxReader {
  let committedSnapshot = store.getSnapshot();
  let committedKeys: ReadonlySet<PropertyKey> = new Set();
  let lastChecked = committedSnapshot;
  let version = 0;
  let notifyStoreChange: (() => void) | null = null;

  const getVersion = (): number => {
    const latest = store.getSnapshot();
    if (!Object.is(lastChecked, latest)) {
      lastChecked = latest;
      if (hasTrackedInboxDiff(committedSnapshot, latest, committedKeys)) {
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

  const commitRender = (pass: TrackedInboxRenderPass): void => {
    const { snapshot, accessed } = pass.finish();
    committedSnapshot = snapshot;
    committedKeys = accessed;
    const latest = store.getSnapshot();
    lastChecked = latest;
    if (hasTrackedInboxDiff(snapshot, latest, accessed)) {
      version += 1;
      notifyStoreChange?.();
    }
  };

  return { store, subscribe, getVersion, commitRender };
}

function useTrackedInboxStore(
  store: WorkbenchInboxTrackedStore | null,
  actions: WorkbenchInboxActions | undefined,
): InboxState | null {
  const [reader, setReader] = useState<TrackedInboxReader | null>(() =>
    store ? createTrackedInboxReader(store) : null,
  );
  const activeReader =
    store === null
      ? null
      : reader && reader.store === store
        ? reader
        : createTrackedInboxReader(store);
  if (activeReader !== reader) {
    setReader(activeReader);
  }
  useSyncExternalStore(
    activeReader ? activeReader.subscribe : NOOP_SUBSCRIBE,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
  );

  // Per-render tracking pass pinned to this render's snapshot: aborted React 19
  // concurrent renders cannot pollute subscriptions, and conditional keys that
  // stop being read are pruned on commit.
  const renderPass = store ? createTrackedInboxRenderPass(store, actions) : null;

  useLayoutEffect(() => {
    if (!activeReader || !renderPass) return;
    activeReader.commitRender(renderPass);
  });

  return renderPass ? renderPass.proxy : null;
}

/** Read only the stable Inbox actions without subscribing to unread or feed updates. */
export const useWorkbenchInboxActions = (): WorkbenchInboxActions => {
  const actions = useContext(WorkbenchInboxActionsContext);
  if (actions) return actions;
  const fallback = use(WorkbenchInboxContext);
  if (fallback === undefined) {
    throw new Error('useWorkbenchInboxActions must be used inside <WorkbenchInboxProvider>');
  }
  return fallback;
};

/** Read only aggregate Inbox badge counts and stable actions without subscribing
 *  to `inboxSessions`, `unreadBySession`, pagination cursors, or loading flags. */
export const useWorkbenchInboxBadge = (): WorkbenchInboxBadge => {
  const badge = useContext(WorkbenchInboxBadgeContext);
  if (badge) return badge;
  const fallback = use(WorkbenchInboxContext);
  if (fallback === undefined) {
    throw new Error('useWorkbenchInboxBadge must be used inside <WorkbenchInboxProvider>');
  }
  return fallback;
};

/** Subscribe to a single session's unread count without re-rendering on other
 *  sessions' unread or feed updates. */
export const useSessionUnreadCount = (sessionId: string | null | undefined): number => {
  const store = useContext(WorkbenchInboxStoreContext);
  const subscribe = useCallback(
    (onStoreChange: () => void) => {
      if (!store || !sessionId) return () => undefined;
      return store.subscribeSessionUnread(sessionId, onStoreChange);
    },
    [store, sessionId],
  );
  const getSnapshot = useCallback(
    () => (store && sessionId ? store.getSessionUnread(sessionId) : 0),
    [store, sessionId],
  );
  const count = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  if (store) return count;
  const fallback = use(WorkbenchInboxContext);
  if (!fallback || !sessionId) return 0;
  return fallback.unreadBySession[sessionId] ?? 0;
};

/** Read the shared Inbox state.
 *
 *  Pass ``feed: false`` when the component only reads the unread map (badges,
 *  a session's own dot) and never renders ``inboxSessions``. That is what keeps
 *  the 30-row page off routes that show no feed; declaring what you read, rather
 *  than which route you are on, is what keeps the rule true for a route added
 *  later.
 *
 *  Inside `<WorkbenchInboxProvider>`, property reads are tracked so consumers
 *  such as `AppShell` (`{ totalUnread }`) do not re-render on unrelated
 *  `inboxSessions` or per-session unread churn. */
export const useWorkbenchInbox = (options?: { feed?: boolean }): InboxState => {
  const store = useContext(WorkbenchInboxStoreContext);
  const actions = useContext(WorkbenchInboxActionsContext);
  const tracked = useTrackedInboxStore(store, actions);
  const fallback = tracked ? undefined : use(WorkbenchInboxContext);
  const feed = options?.feed ?? true;
  const activateFeed = actions?.activateFeed ?? fallback?.activateFeed;
  useEffect(() => {
    if (!feed || !activateFeed) return;
    return activateFeed();
  }, [activateFeed, feed]);
  if (tracked) return tracked;
  if (fallback === undefined) {
    throw new Error('useWorkbenchInbox must be used inside <WorkbenchInboxProvider>');
  }
  return fallback;
};
