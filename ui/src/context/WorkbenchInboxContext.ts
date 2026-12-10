import { createContext, use, useCallback, useContext, useEffect, useState, useSyncExternalStore } from 'react';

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
  initial: InboxState = INITIAL_INBOX_STATE,
): WorkbenchInboxTrackedStore {
  let current = initial;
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

interface TrackedInboxReader {
  store: WorkbenchInboxTrackedStore;
  subscribe: (onStoreChange: () => void) => () => void;
  getVersion: () => number;
  proxyForVersion: (version: number) => InboxState;
}

const NOOP_SUBSCRIBE = () => () => undefined;
const ZERO_VERSION = () => 0;

function createTrackedInboxReader(store: WorkbenchInboxTrackedStore): TrackedInboxReader {
  const accessed = new Map<PropertyKey, unknown>();
  let lastChecked = store.getSnapshot();
  let version = 0;
  let cachedVersion = -1;
  let cachedProxy: InboxState | null = null;

  const getVersion = (): number => {
    const latest = store.getSnapshot();
    if (!Object.is(lastChecked, latest)) {
      lastChecked = latest;
      for (const [key, prevVal] of accessed) {
        if (!Object.is(prevVal, Reflect.get(latest, key))) {
          version += 1;
          break;
        }
      }
    }
    return version;
  };

  const subscribe = (onStoreChange: () => void): (() => void) =>
    store.subscribe(() => {
      const before = version;
      if (getVersion() !== before) {
        onStoreChange();
      }
    });

  const proxyForVersion = (targetVersion: number): InboxState => {
    if (cachedProxy !== null && cachedVersion === targetVersion) {
      return cachedProxy;
    }
    cachedVersion = targetVersion;
    cachedProxy = new Proxy(store.getSnapshot(), {
      get(_target, prop, receiver) {
        const live = store.getSnapshot();
        const val = Reflect.get(live, prop, receiver);
        accessed.set(prop, val);
        return val;
      },
      has(_target, prop) {
        return Reflect.has(store.getSnapshot(), prop);
      },
      ownKeys() {
        return Reflect.ownKeys(store.getSnapshot());
      },
      getOwnPropertyDescriptor(_target, prop) {
        return Reflect.getOwnPropertyDescriptor(store.getSnapshot(), prop);
      },
    });
    return cachedProxy;
  };

  return { store, subscribe, getVersion, proxyForVersion };
}

function useTrackedInboxStore(store: WorkbenchInboxTrackedStore | null): InboxState | null {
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
  const version = useSyncExternalStore(
    activeReader ? activeReader.subscribe : NOOP_SUBSCRIBE,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
    activeReader ? activeReader.getVersion : ZERO_VERSION,
  );
  return activeReader ? activeReader.proxyForVersion(version) : null;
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
  const tracked = useTrackedInboxStore(store);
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
