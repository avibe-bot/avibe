import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import i18n from 'i18next';

import { ApiError, INBOX_READ_CACHE_TTL_MS, useApi } from './ApiContext';
import type { ArchiveUnavailableSummary, InboxFeedResult, InboxFirstLetter, InboxSession } from './ApiContext';
import { inboxReadStartedAt } from '../lib/apiClient/domains/sessionsApi';
import { ToastContext } from './ToastContext';
import { seenThread } from '../components/workbench/letters/threadsApi';
import type { ShownRevisionEntry } from '../lib/messageRevision';
import {
  WorkbenchInboxActionsContext,
  WorkbenchInboxContext,
  WorkbenchInboxStoreContext,
  createWorkbenchInboxTrackedStore,
  type InboxFeedStatus,
  type InboxLoadMoreGoal,
  type InboxState,
  type WorkbenchInboxActions,
} from './WorkbenchInboxContext';
import { useNotificationPreferences } from './NotificationPreferencesContext';
import { useBotRoster } from './BotRosterContext';
import { badgeTotal as loudUnread, inboxCategory, isCategoryLoud, unreadByCategory as splitUnread, type InboxCategory } from '../lib/notificationPreferences';
import { sessionActivityInboxAction } from '../lib/inboxActivity';
import { seenChats } from '../lib/seenChats';
import { syncFaviconBadge } from '../lib/faviconBadge';
import { useConsumerActivation } from '../lib/useConsumerActivation';
import {
  hasAndroidLocalNotifications, hasNativeCapability, isAndroidNativeShell, reconcileNativeNotifications, setNativeBadge,
  syncAndroidLocalNotifications, watchNativeCompatibilityReady,
} from '../lib/native';
import { onPageReactivated } from '../lib/pageActivity';
import {
  createWorkbenchSessionReadOwnership,
  type WorkbenchSessionReadStamp,
} from '../lib/workbenchSessionReadOwnership';
import { inboxRowStale } from '../lib/inboxPreview';
import {
  collectHeldCommits,
  dropFromHold,
  projectDisplayedFirstLetters,
  projectDisplayedUnread,
  reconcileHoldWithServer,
  startOrJoinMarkAllHold,
  type HeldMarkAll,
  type PendingUnreadProjection,
} from '../lib/inboxMarkAllHold';
import { isBotSessionId } from '../lib/bots';
import {
  getLocalSnapshotPrincipal,
  readLocalSnapshot,
  subscribeLocalSnapshotPrincipal,
  writeLocalSnapshot,
} from '../lib/localSnapshots';
import {
  listLocalStoreSessions,
  type LocalStoreStoredSession,
} from '../lib/localStore';

const PAGE_SIZE = 30;

function nativeInboxReadAsOf(result: InboxFeedResult, legacyAsOf: number): number {
  // A cache-bypassing GET can still join an older request. Android must not
  // retire a notification newer than that request; iOS keeps its shipped policy.
  // An untracked map cannot prove that a delivered notification was read.
  return isAndroidNativeShell() ? (inboxReadStartedAt(result) ?? NaN) : legacyAsOf;
}
// Pages one "Load more" reads, at most, looking for a row the reader's view shows.
const LOAD_MORE_MAX_PAGES = 10;

// The first page and the unread map as last read, so a cold start paints the
// feed before ``listInbox`` answers (docs/plans/web-ui-local-cache.md).
const INBOX_SNAPSHOT_KEY = 'inbox:first-page';
const INBOX_SNAPSHOT_SCHEMA = 1;
const INBOX_SNAPSHOT_WRITE_DELAY_MS = 1000;
const MARK_ALL_HOLD_MS = 6000;
const MARK_ALL_TOAST_KEY = 'inbox-mark-all-read';
/** Internal sentinel indicating more stored sessions exist in `localStore` for
 *  offline paging. Never sent to `/api/inbox` and cleared on live reads. */
const OFFLINE_LOCAL_STORE_CURSOR = '__avibe_local_store_offline__';

function inboxSessionFromLocalStore(
  stored: LocalStoreStoredSession,
  unreadCount: number,
): InboxSession | null {
  const { session, lastActiveAt, latestPreviewMessage, latestSummaryMessage, summary } = stored;
  // Server `list_inbox_sessions` lists only conversations with an `inboxPreview` reply.
  if (!latestPreviewMessage) return null;
  const summarySource = latestSummaryMessage ?? latestPreviewMessage;
  const activity = summarySource.delivered_at || summarySource.created_at
    || lastActiveAt || session.last_active_at || session.updated_at || session.created_at;
  const previewAt = latestPreviewMessage.delivered_at || latestPreviewMessage.created_at || null;
  const category: InboxCategory = isBotSessionId(session.id) || session.visibility === 'topic' ? 'bot' : 'session';
  return {
    session_id: session.id,
    scope_id: session.scope_id ?? null,
    project_id: session.project_id ?? null,
    project_name: null,
    title: session.title ?? null,
    last_activity_at: activity,
    last_message_author: summarySource.author ?? null,
    partner: session.partner ?? null,
    agent_backend: session.agent_backend ?? null,
    summary: summary ?? null,
    preview_message_id: latestPreviewMessage.id,
    preview_text: latestPreviewMessage.text ?? '',
    preview_at: previewAt,
    unread_count: unreadCount,
    unread: unreadCount > 0,
    category,
  };
}

type InboxSnapshot = {
  sessions: InboxSession[];
  unread: Record<string, number>;
  categories?: Record<string, InboxCategory>;
  firstLetters?: InboxFirstLetter[];
};

function normalizeFirstLetters(raw: unknown): InboxFirstLetter[] {
  if (!Array.isArray(raw) || raw.length === 0) return [];
  const out: InboxFirstLetter[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const row = item as Partial<InboxFirstLetter>;
    if (
      typeof row.id !== 'string' || !row.id
      || typeof row.letter !== 'string' || !row.letter
      || typeof row.address !== 'string' || !row.address
      || typeof row.partner !== 'string'
      || typeof row.at !== 'string'
      || typeof row.rang_at !== 'string'
      || typeof row.text !== 'string'
    ) {
      continue;
    }
    out.push({
      id: row.id,
      letter: row.letter,
      address: row.address,
      partner: row.partner,
      name: typeof row.name === 'string' && row.name ? row.name : null,
      at: row.at,
      rang_at: row.rang_at,
      text: row.text,
    });
  }
  return out;
}

function sameFirstLetters(a: readonly InboxFirstLetter[], b: readonly InboxFirstLetter[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const x = a[i];
    const y = b[i];
    if (
      x.id !== y.id
      || x.letter !== y.letter
      || x.address !== y.address
      || x.partner !== y.partner
      || x.name !== y.name
      || x.at !== y.at
      || x.rang_at !== y.rang_at
      || x.text !== y.text
    ) {
      return false;
    }
  }
  return true;
}

function sameCategoryMap(a: Record<string, InboxCategory>, b: Record<string, InboxCategory>): boolean {
  if (a === b) return true;
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (a[key] !== b[key] || !Object.prototype.hasOwnProperty.call(b, key)) return false;
  }
  return true;
}

function normalizeCategoryMap(raw: unknown): Record<string, InboxCategory> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const out: Record<string, InboxCategory> = {};
  for (const [sessionId, value] of Object.entries(raw as Record<string, unknown>)) {
    if (value === 'bot' || value === 'session') out[sessionId] = value;
  }
  return out;
}

function extractRowCategories(rows: readonly InboxSession[]): Record<string, InboxCategory> {
  const out: Record<string, InboxCategory> = {};
  for (const row of rows) {
    if (row.category === 'bot' || row.category === 'session') out[row.session_id] = row.category;
  }
  return out;
}

function sameUnreadMap(a: Record<string, number>, b: Record<string, number>): boolean {
  if (a === b) return true;
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (a[key] !== b[key] || !Object.prototype.hasOwnProperty.call(b, key)) return false;
  }
  return true;
}

function sameMarkedSet(a: ReadonlySet<string>, b: ReadonlySet<string>): boolean {
  if (a === b) return true;
  if (a.size !== b.size) return false;
  for (const id of a) {
    if (!b.has(id)) return false;
  }
  return true;
}

/** Exclude sessions explicitly marked unread (the server lists a chat in `marked_unread`
 *  only when no real message in it is unread, so `count <= 1` never drops a real notification)
 *  so the native App never retains or brings back delivered notifications for them. */
function unreadMapForNativeReconcile(
  map: Record<string, number> | undefined,
  marked?: readonly string[] | ReadonlySet<string>,
): Record<string, number> | undefined {
  if (!map || !marked) return map;
  const markedSet = marked instanceof Set ? marked : new Set(marked);
  if (markedSet.size === 0) return map;
  let changed = false;
  const next: Record<string, number> = {};
  for (const [sessionId, count] of Object.entries(map)) {
    if (markedSet.has(sessionId) && (count || 0) <= 1) {
      changed = true;
      continue;
    }
    next[sessionId] = count;
  }
  return changed ? next : map;
}

const parseInboxSnapshot = (value: unknown): InboxSnapshot | null => {
  if (!value || typeof value !== 'object') return null;
  const { sessions, unread, categories } = value as Partial<InboxSnapshot>;
  if (!Array.isArray(sessions) || !unread || typeof unread !== 'object') return null;
  const rowsValid = sessions.every((row) =>
    row && typeof row === 'object'
    && typeof row.session_id === 'string'
    && typeof row.last_activity_at === 'string');
  const countsValid = Object.values(unread).every((count) => typeof count === 'number');
  if (!rowsValid || !countsValid) return null;
  const normalizedCategories = normalizeCategoryMap(categories);
  const normalizedLetters = normalizeFirstLetters((value as Partial<InboxSnapshot>).firstLetters);
  return {
    sessions: sessions.slice(0, PAGE_SIZE),
    unread,
    ...(normalizedCategories ? { categories: normalizedCategories } : {}),
    ...(normalizedLetters.length > 0 ? { firstLetters: normalizedLetters } : {}),
  };
};

// Sort matches the backend keyset order: last activity (any author) desc, then
// session_id desc as the stable tie-break, so client upserts stay consistent
// with server-paginated pages.
const byActivityDesc = (a: InboxSession, b: InboxSession): number => {
  if (a.last_activity_at !== b.last_activity_at) {
    return a.last_activity_at < b.last_activity_at ? 1 : -1;
  }
  if (a.session_id === b.session_id) return 0;
  return a.session_id < b.session_id ? 1 : -1;
};

const upsertSession = (list: InboxSession[], row: InboxSession): InboxSession[] => {
  const next = list.filter((s) => s.session_id !== row.session_id);
  next.push(row);
  next.sort(byActivityDesc);
  return next;
};

const appendPage = (prev: InboxSession[], page: InboxSession[]): InboxSession[] => {
  const incoming = new Map(page.map((row) => [row.session_id, row]));
  const merged = prev.map((row) => incoming.get(row.session_id) ?? row);
  const seen = new Set(prev.map((row) => row.session_id));
  for (const row of page) if (!seen.has(row.session_id)) merged.push(row);
  merged.sort(byActivityDesc);
  return merged;
};

type TargetedInboxSnapshot = {
  row: InboxSession | null;
};

// A mark-read or mark-unread the server has not answered yet. ``restore`` is the
// count a failed write puts back (and ``restoreMarked`` its manual mark state).
// ``cleared`` is set for bounded mark-read commits (with ``untilMessageId``) so
// the row stays at ``serverCount - cleared`` instead of flickering to 0 while
// the write is in flight.
type PendingRead = {
  kind: 'read' | 'unread';
  operation: WorkbenchSessionReadStamp;
  restore: number;
  restoreMarked: boolean;
  cleared?: number;
};

/** Provider that owns the Inbox state shared across WorkbenchSidebar + InboxPage.
 *
 *  Connects to ``/api/events`` and updates the per-session feed in place:
 *  ``inbox.session.updated``
 *  upserts + re-sorts a card (the realtime "bump to top"), ``inbox.unread.changed``
 *  refreshes the unread map after a mark-read elsewhere. Each (re)connect also
 *  does a full ``refresh()`` so events missed while the socket was down (the
 *  broker has no replay) are recovered. The provider value is memoized per
 *  [[feedback_react_context_value_memoize]] so consumer ``useEffect`` hooks that
 *  depend on context functions don't re-fire on every parent render. */
export const WorkbenchInboxProvider = ({ children }: { children: ReactNode }) => {
  const api = useApi();
  // Optional: unit tests often mount WorkbenchInboxProvider without ToastProvider.
  const toastContext = useContext(ToastContext);
  // Two different appetites behind one provider: the unread map badges the
  // favicon and the app icon on every route, while the paged feed is rendered
  // only by the sidebar and the Inbox page. Splitting them is what lets an admin
  // route keep its badge without paying for 30 rows of feed it never shows.
  const { active: feedActive, isActive: isFeedActive, activate: activateFeed } =
    useConsumerActivation();
  const [inboxSessions, setInboxSessions] = useState<InboxSession[]>([]);
  const archiveUnavailable = useMemo<ArchiveUnavailableSummary | null>(() => {
    const ids = inboxSessions
      .filter((s) => s.archive_unavailable)
      .map((s) => s.session_id);
    if (ids.length === 0) return null;
    return {
      code: 'archive_unavailable',
      affected_session_ids: ids,
      recovery_action: 'restore_matching_archive',
    };
  }, [inboxSessions]);
  const [firstLetters, setFirstLetters] = useState<InboxFirstLetter[]>([]);
  const [appBadgeFirstLettersCount, setAppBadgeFirstLettersCount] = useState(0);
  const [unreadBySession, setUnreadBySession] = useState<Record<string, number>>({});
  const [markedUnread, setMarkedUnread] = useState<ReadonlySet<string>>(() => new Set());
  // Unread map for the OS app-icon badge (PWA setAppBadge / native badge):
  // excludes any held "Mark all read" clear until its writes actually go, so
  // closing the app during the 6 s undo window never leaves the app icon at 0.
  const [appBadgeUnreadBySession, setAppBadgeUnreadBySession] = useState<Record<string, number>>({});
  // Manual-mark set projected consistently with `appBadgeUnreadBySession` (retaining held
  // manual marks during the 6 s undo window) so Android local notifications never receive
  // synthetic counts for held manual marks.
  const [appBadgeMarkedUnread, setAppBadgeMarkedUnread] = useState<ReadonlySet<string>>(() => new Set());
  const [categoryBySession, setCategoryBySession] = useState<Record<string, InboxCategory>>({});
  // Raw server unread counts (before pending single-session clears or the 6 s mark-all hold).
  const serverUnreadRef = useRef<Record<string, number>>({});
  const serverCategoriesRef = useRef<Record<string, InboxCategory>>({});
  // Raw server first-letter rows (owner only) and in-flight `threads/seen` commits.
  const serverFirstLettersRef = useRef<InboxFirstLetter[]>([]);
  const pendingSeenLettersRef = useRef<Set<string>>(new Set());
  // Raw server marked_unread ids (before pending single-session writes or the 6 s mark-all hold).
  const serverMarkedUnreadRef = useRef<Set<string>>(new Set());
  const markedUnreadRef = useRef<ReadonlySet<string>>(markedUnread);
  useLayoutEffect(() => {
    markedUnreadRef.current = markedUnread;
  }, [markedUnread]);
  // Active "Mark all read" 6 s hold; writes fire on toast leave/replace or in-app navigation.
  const heldAllRef = useRef<HeldMarkAll | null>(null);
  const holdTokenRef = useRef(0);
  const holdToastDismissRef = useRef<(() => void) | null>(null);
  const holdFallbackTimerRef = useRef<number | null>(null);
  // Bumped on every authoritative whole-account unread map so the PWA/native badge
  // effect still reasserts the icon badge even when the counts are unchanged.
  const [unreadReassertEpoch, setUnreadReassertEpoch] = useState(0);
  // What ``markRead`` clears, read where it is called. A layout effect, so the
  // count a child's passive effect or a click sees is already the rendered one.
  const unreadBySessionRef = useRef(unreadBySession);
  useLayoutEffect(() => {
    unreadBySessionRef.current = unreadBySession;
  }, [unreadBySession]);
  // Becomes true the first time the server hands us an authoritative whole-account
  // unread map. Until then ``totalUnread`` is only the empty-map default of 0,
  // which must NOT drive the app-icon badge: the push service worker may have set
  // a real badge while the app was closed, so a premature ``clearAppBadge()`` on a
  // slow or failed initial load would wipe a still-accurate count. (The realtime
  // session.updated/archived merges adjust a prior map, so they are not themselves
  // a first authoritative load and deliberately do not flip this.)
  const [unreadLoaded, setUnreadLoaded] = useState(false);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  // Whether this window's feed has had a live answer. Distinct from the snapshot
  // (rows painted before any answer) and from ``loading`` (any read, including a
  // refresh of a feed that is already known): a consumer with no rows tells
  // "still reading" from "the read failed" by this, not by a read having ended.
  // The ref is what a read checks when it settles, before React renders.
  const [feedStatus, setFeedStatus] = useState<InboxFeedStatus>('pending');
  const feedStatusRef = useRef<InboxFeedStatus>('pending');
  const feedLoadedRef = useRef(false);
  const setFeedStatusTracked = useCallback((next: InboxFeedStatus) => {
    feedStatusRef.current = next;
    setFeedStatus(next);
  }, []);
  const feedReadStarted = useCallback(() => {
    if (!feedLoadedRef.current) setFeedStatusTracked('pending');
  }, [setFeedStatusTracked]);
  const feedReadFailed = useCallback(() => {
    if (!feedLoadedRef.current) setFeedStatusTracked('failed');
  }, [setFeedStatusTracked]);
  // Mirror the cursor into a ref so ``loadMore`` can read the latest value
  // without re-creating its identity (and the context value) on every page.
  const cursorRef = useRef<string | null>(null);
  cursorRef.current = nextCursor;
  // Last real server cursor received for the current live window, preserved
  // across transient Load-more failures so the next tap retries the server
  // first instead of terminating server pagination early.
  const serverCursorRef = useRef<string | null>(null);
  const applyNextCursor = useCallback((cursor: string | null) => {
    // A queued feed intent may start from the completing request's finally
    // block, before React renders the state update. Commit both owners together
    // so that intent always reads the logically latest cursor.
    if (cursor !== OFFLINE_LOCAL_STORE_CURSOR) {
      serverCursorRef.current = cursor;
    }
    cursorRef.current = cursor;
    setNextCursor(cursor);
  }, []);
  // Mirror the loaded feed so ``reconcile`` can size its re-read to the current
  // window without depending on (and re-identifying with) ``inboxSessions``.
  const inboxSessionsRef = useRef<InboxSession[]>([]);
  inboxSessionsRef.current = inboxSessions;
  // Local snapshot state. ``seededIdsRef`` holds the rows painted from the
  // snapshot and not yet confirmed by a live read; ``authoritativePrincipalRef``
  // is the reader the live feed was read for, set by the first whole-window
  // commit after it was last cleared (a change of reader clears it). Once the
  // feed has committed, the snapshot is never applied again in this document.
  const seededIdsRef = useRef<Set<string>>(new Set());
  const seededPrincipalRef = useRef<string | null>(null);
  const offlineFallbackEpochRef = useRef(0);
  // True after a 401/403 refusal for the current reader: never refill the feed
  // from `localStore` on a later network error until a live read succeeds or
  // the reader changes.
  const refusedByServerRef = useRef(false);
  const authoritativePrincipalRef = useRef<string | null>(null);
  const feedCommittedRef = useRef(false);
  const wholeUnreadAppliedRef = useRef(false);
  const markFeedAuthoritative = useCallback(() => {
    refusedByServerRef.current = false;
    feedCommittedRef.current = true;
    feedLoadedRef.current = true;
    setFeedStatusTracked('loaded');
    seededIdsRef.current.clear();
    seededPrincipalRef.current = null;
    authoritativePrincipalRef.current ??= getLocalSnapshotPrincipal();
  }, [setFeedStatusTracked]);
  // Only the very first mount does the destructive first-page refresh; every
  // later effect rerun — such as an ``api`` identity change after a locale switch
  // — reconciles the loaded window instead, so a non-resume
  // rerun never collapses a multi-page feed back to page one.
  const initialFetched = useRef(false);
  // Every Inbox read shares one ordering fence. This covers page-one refresh,
  // cursor reads, resume reconcile, and the targeted foreground-restore read.
  const readOwnershipRef = useRef(createWorkbenchSessionReadOwnership());
  // Broad reads and cursor reads both own the feed. Serialize every feed read
  // and preserve trailing intents so response completion order cannot discard a
  // recovery snapshot or a page the user asked to load.
  const refreshPendingRef = useRef(false);
  const reconcilePendingRef = useRef(false);
  const loadMorePendingRef = useRef(false);
  const broadReadInFlightRef = useRef(false);
  const cursorReadsInFlightRef = useRef(0);
  const refreshRunnerRef = useRef<() => void>(() => {});
  const reconcileRunnerRef = useRef<() => void>(() => {});
  const loadMoreRunnerRef = useRef<() => void>(() => {});
  const reconcileSessionRef = useRef<(sessionId: string) => void>(() => {});
  const refreshLoadingGenerationRef = useRef(0);
  // A "Load more" is one pursuit, however many pages it takes: it reads on until a
  // page brings a row the reader's view shows (``goal``), the feed ends, or
  // ``LOAD_MORE_MAX_PAGES`` pages showed nothing. ``loadingMore`` is true for the
  // whole of it, from the click on, including while its first page waits behind a
  // broad read, so a click is never left without an answer. While it is set, a
  // page read is in flight or queued; every path that drops both ends it.
  const loadMorePursuitRef = useRef<{ goal: InboxLoadMoreGoal; pages: number } | null>(null);
  const endLoadMore = useCallback(() => {
    loadMorePursuitRef.current = null;
    setLoadingMore(false);
  }, []);
  // Targeted foreground restores own one session independently from the
  // windowed feed. Keep their latest committed values so a later whole-feed
  // replacement cannot erase a restored card merely because the row sorts
  // outside the page; a later broad omission revalidates them by exact id.
  // Counts-only reads own no feed state, so they never join the feed read
  // intents above. They still serialize against themselves: a resume fires
  // visibilitychange, focus and online together, and one map is enough.
  const unreadReadInFlightRef = useRef(false);
  const unreadReadPendingRef = useRef(false);
  const unreadReadRunnerRef = useRef<() => void>(() => {});
  // Every read currently in flight that would commit a WHOLE account map: the two
  // broad feed reads and the counts-only read. Membership alone proves nothing —
  // what makes one a payer is that it is still current for ``inbox-unread``, which
  // is exactly what raising the debt takes away. Kept as stamps rather than a
  // counter for that reason.
  const wholeUnreadReadsInFlightRef = useRef<Set<WorkbenchSessionReadStamp>>(new Set());
  // ``flushFeedReadIntent`` is the one place a scheduled payer can disappear, and it
  // is defined above the settle it then has to re-run. Same runner-ref shape as the
  // reads below.
  const settleWholeUnreadRef = useRef<() => void>(() => {});
  const discardRevokedInboxRef = useRef<() => void>(() => {});
  // "No whole-account map currently describes this account." The unread map is the
  // one thing here with no demand gate at all — every route badges it — so this is
  // the debt that keeps it live independently of which read was supposed to pay it:
  // true until one arrives, true again whenever something voids the scope the current
  // map described or moves counts it cannot describe (see ``oweWholeUnread`` for the
  // edges). Every read that can deliver a whole map is allowed to fail, be
  // invalidated, or be dropped by the demand gate; what must not happen is the debt
  // being forgotten with it. Distinct from ``unreadLoaded``, which is one-way and
  // answers a different question (may this document touch the OS badge at all).
  //
  // A ref and not state, because it is read where it is spent: ``settleWholeUnread``
  // runs from the producers as well as from an effect, so it cannot wait a render to
  // learn whether anything is still owed — and once the producers pay it themselves,
  // a re-render on the same fact would be a second owner of that payment.
  const wholeUnreadOwedRef = useRef(true);
  const targetedSnapshotsRef = useRef<Map<string, TargetedInboxSnapshot>>(new Map());
  const targetedReadInFlightRef = useRef<Set<string>>(new Set());
  const targetedReadPendingRef = useRef<Set<string>>(new Set());
  const committedWholeUnreadGenerationRef = useRef(0);
  // Mark-read is optimistic: a session reads as read the moment the user reads
  // it, and the write follows. One entry per session, the latest write still
  // out. It owns the session's count only while its stamp is mutation-current
  // for the session, so an event or a later write about the session takes over
  // without telling it (see ``pendingReadOwns``).
  const pendingReadsRef = useRef<Map<string, PendingRead>>(new Map());
  // Tracks in-flight network mutations per session AND kind so every write waits for any
  // still-in-flight write of the OPPOSITE kind (mark-read <-> mark-unread), regardless of
  // how many same-kind writes arrived in between, while same-kind mark-reads stay concurrent.
  const inFlightSessionWriteRef = useRef<
    Map<string, { read?: Promise<void>; unread?: Promise<void> }>
  >(new Map());
  const pendingReadOwns = useCallback(
    (sessionId: string, pending: PendingRead) =>
      readOwnershipRef.current.isMutationCurrent(pending.operation, [
        `inbox-session:${sessionId}`,
        `inbox-unread-session:${sessionId}`,
      ]),
    [],
  );
  const ownedPendingReads = useCallback((): Map<string, PendingUnreadProjection> => {
    const owned = new Map<string, PendingUnreadProjection>();
    for (const [sessionId, pending] of pendingReadsRef.current) {
      if (!pendingReadOwns(sessionId, pending)) continue;
      owned.set(sessionId, pending.kind === 'unread' ? 'unread' : (pending.cleared ?? null));
    }
    return owned;
  }, [pendingReadOwns]);
  const clearHoldTimer = useCallback(() => {
    if (holdFallbackTimerRef.current !== null) {
      window.clearTimeout(holdFallbackTimerRef.current);
      holdFallbackTimerRef.current = null;
    }
  }, []);
  const dismissHoldToast = useCallback(() => {
    clearHoldTimer();
    const dismiss = holdToastDismissRef.current;
    holdToastDismissRef.current = null;
    dismiss?.();
  }, [clearHoldTimer]);
  const syncProjectedUnread = useCallback(() => {
    const pending = ownedPendingReads();
    const nextDisplayed = projectDisplayedUnread(serverUnreadRef.current, heldAllRef.current, pending);
    const nextApp = projectDisplayedUnread(serverUnreadRef.current, null, pending);
    const nextAppMarked = new Set<string>(serverMarkedUnreadRef.current);
    for (const [sessionId, op] of pending) {
      if (op === 'unread') nextAppMarked.add(sessionId);
      else if (op === null) nextAppMarked.delete(sessionId);
    }
    const nextMarked = new Set<string>(nextAppMarked);
    if (heldAllRef.current) {
      for (const sessionId of heldAllRef.current.entries.keys()) nextMarked.delete(sessionId);
    }
    const nextFirstLetters = projectDisplayedFirstLetters(
      serverFirstLettersRef.current,
      heldAllRef.current,
      pendingSeenLettersRef.current,
    );
    const nextAppFirstLetters = projectDisplayedFirstLetters(
      serverFirstLettersRef.current,
      null,
      pendingSeenLettersRef.current,
    ).length;
    unreadBySessionRef.current = nextDisplayed;
    markedUnreadRef.current = nextMarked;
    setUnreadBySession((prev) => (sameUnreadMap(prev, nextDisplayed) ? prev : nextDisplayed));
    setMarkedUnread((prev) => (sameMarkedSet(prev, nextMarked) ? prev : nextMarked));
    setAppBadgeUnreadBySession((prev) => (sameUnreadMap(prev, nextApp) ? prev : nextApp));
    setAppBadgeMarkedUnread((prev) => (sameMarkedSet(prev, nextAppMarked) ? prev : nextAppMarked));
    setFirstLetters((prev) => (sameFirstLetters(prev, nextFirstLetters) ? prev : nextFirstLetters));
    setAppBadgeFirstLettersCount((prev) => (prev === nextAppFirstLetters ? prev : nextAppFirstLetters));
  }, [ownedPendingReads]);
  // Keep owned pending reads' restore counts synced with the newest server map.
  const syncPendingRestores = useCallback((map: Record<string, number>, markedList?: readonly string[]) => {
    const markedSet = Array.isArray(markedList) ? new Set(markedList) : null;
    for (const [sessionId, pending] of pendingReadsRef.current) {
      if (!pendingReadOwns(sessionId, pending)) continue;
      const restore = map[sessionId] ?? 0;
      const restoreMarked = markedSet ? markedSet.has(sessionId) : (restore > 0 && pending.restoreMarked);
      pendingReadsRef.current.set(sessionId, { ...pending, restore, restoreMarked });
    }
  }, [pendingReadOwns]);

  /** The feed's first read, or its silent catch-up, got no answer yet and waits for one. "Load more" does not wait with it. */
  const feedUnansweredRef = useRef(false);
  const reconcileUnansweredRef = useRef(false);
  const mayPageMeanwhile = useCallback(() => (
    feedUnansweredRef.current || reconcileUnansweredRef.current || cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR
  ), []);
  const flushFeedReadIntent = useCallback(() => {
    if (cursorReadsInFlightRef.current > 0) return;
    if (broadReadInFlightRef.current) {
      if (!loadMorePendingRef.current) return;
      if (!isFeedActive()) {
        loadMorePendingRef.current = false;
        if (loadMorePursuitRef.current) endLoadMore();
      } else if (mayPageMeanwhile()) {
        loadMorePendingRef.current = false;
        loadMoreRunnerRef.current();
      }
      return;
    }
    // Every intent queued here reads the FEED, so the demand gate applies to it
    // exactly as it applies to a first read: with no feed consumer left, a
    // 30-row page would be fetched for a document that renders a badge. Dropping
    // it loses nothing, because activation re-reads unconditionally (page one
    // when nothing was loaded, reconcile otherwise) — the same argument that
    // lets ``onConnected`` return early. It matters most right after
    // ``discardAuthorizedFeed``: invalidating the read in flight is itself what
    // queues a replacement refresh, which would repopulate the rows that branch
    // just dropped, off-route and in parallel with the counts-only read.
    //
    // That argument covers the FEED half of the dropped read. The whole-account
    // unread map it was also carrying is a different matter, because no route is
    // exempt from badging that — the debt is ``wholeUnreadOwedRef``, and the demand
    // edge that caused this drop is what makes the counts effect pay it.
    if (!isFeedActive()) {
      const droppedWholeMapRead = refreshPendingRef.current || reconcilePendingRef.current;
      refreshPendingRef.current = false;
      reconcilePendingRef.current = false;
      loadMorePendingRef.current = false;
      if (loadMorePursuitRef.current) endLoadMore();
      // A queued refresh/reconcile was ALSO the scheduled payment for the unread
      // debt, and dropping it here is the moment that payment stops existing.
      // Re-settling is what turns the drop into the counts-only read the debt is
      // still owed, instead of a silently unpaid one.
      if (droppedWholeMapRead) settleWholeUnreadRef.current();
      return;
    }
    if (refreshPendingRef.current) {
      refreshPendingRef.current = false;
      // A replacement refresh owns the same top-of-feed recovery as a pending
      // reconcile, so one authoritative read satisfies both intents.
      reconcilePendingRef.current = false;
      refreshRunnerRef.current();
      return;
    }
    if (reconcilePendingRef.current) {
      reconcilePendingRef.current = false;
      reconcileRunnerRef.current();
      return;
    }
    if (loadMorePendingRef.current) {
      loadMorePendingRef.current = false;
      loadMoreRunnerRef.current();
    }
  }, [endLoadMore, isFeedActive, mayPageMeanwhile]);

  const queueRefreshIntent = useCallback(() => {
    refreshPendingRef.current = true;
    queueMicrotask(flushFeedReadIntent);
  }, [flushFeedReadIntent]);

  const queueReconcileIntent = useCallback(() => {
    reconcilePendingRef.current = true;
    queueMicrotask(flushFeedReadIntent);
  }, [flushFeedReadIntent]);

  const queueLoadMoreIntent = useCallback(() => {
    loadMorePendingRef.current = true;
    queueMicrotask(flushFeedReadIntent);
  }, [flushFeedReadIntent]);

  const acceptSessionMutation = useCallback((sessionId: string) => {
    readOwnershipRef.current.acceptMutation([
      'inbox-feed',
      'inbox-unread',
      `inbox-session:${sessionId}`,
      `inbox-unread-session:${sessionId}`,
    ]);
  }, []);

  const acceptUnreadMutation = useCallback(() => {
    readOwnershipRef.current.acceptMutation(['inbox-unread', 'inbox-unread-all']);
  }, []);

  // One owner of "pay the debt", because recording it does not schedule anything.
  // Raising a debt that is already outstanding is not an edge at all, and the fence
  // only re-arms a read that is still in flight — so a counts read that FAILED and
  // settled leaves a debt no later signal could pay, and the badge would keep
  // revoked counts until some unrelated focus or reconnect. Every producer of the
  // debt calls this instead, and it declines whenever a payment is already on the
  // way:
  //  * a feed consumer exists, so the feed read carries the whole map;
  //  * a counts read is in flight, and the fence its producer just applied is what
  //    makes that read re-read rather than commit pre-change counts.
  // Deferred by a microtask, because a scope restore raises the debt once per
  // restored session: paying on the first of them would have the rest fence the
  // read it just started, turning one burst into a read per event. Same reason
  // ``queueRefreshIntent`` and its siblings defer.
  const settleWholeUnread = useCallback(() => {
    queueMicrotask(() => {
      if (!wholeUnreadOwedRef.current) return;
      // Being in flight is not being a payer. The call that raises the debt fences
      // the reads that started before it, so those will refuse their own unread map
      // — declining on their mere presence is how a debt ends up with nobody left
      // to pay it. Only a read still current for the map can settle this one.
      for (const read of wholeUnreadReadsInFlightRef.current) {
        if (readOwnershipRef.current.isMutationCurrent(read, 'inbox-unread')) return;
      }
      // A queued read is a payment already scheduled: it has not been issued yet, so
      // it will be stamped after this debt and will commit its map.
      if (refreshPendingRef.current || reconcilePendingRef.current || unreadReadPendingRef.current) return;
      // With a feed consumer the whole map rides on the feed read this queues, so the
      // badge is paid without a second request. If demand disappears before it
      // flushes, the gate drops it and re-enters here with no consumer — the branch
      // below. Without one, the counts-only read is the only thing that can pay.
      if (isFeedActive()) {
        queueReconcileIntent();
        return;
      }
      unreadReadRunnerRef.current();
    });
  }, [isFeedActive, queueReconcileIntent]);

  // The mirror of ``applyUnreadMap``: one home for "no whole map describes this
  // account any more". Recording the debt alone is not enough, because a whole-map
  // read that left the server BEFORE this moment cannot describe the counts it is
  // about to commit — and committing it would PAY the debt without satisfying it.
  // So the fence, the debt, and its payment have one owner.
  const oweWholeUnread = useCallback(() => {
    acceptUnreadMutation();
    wholeUnreadOwedRef.current = true;
    settleWholeUnread();
  }, [acceptUnreadMutation, settleWholeUnread]);

  // One home for "an authoritative unread map arrived": set the map and flip
  // ``unreadLoaded`` together so the two can never drift apart. Every whole-account
  // write (refresh / reconcile / unread.changed) goes through here; targeted
  // reads and mark-read responses merge one session without claiming completeness.
  // stable identity, so it never churns the memoized context value. Paying the
  // ``wholeUnreadOwedRef`` debt belongs here for the same reason: this is the only
  // place a whole map is adopted, so no producer has to remember to clear it.
  // A row's own count is the count as of the read that brought its preview. When
  // the map lowers a session (read here, in another tab or on another device), the
  // row's count goes down with it, so a later reply that only a counts read reports
  // shows as newer than the row (``inboxRowStale``). A copy kept for a later merge
  // (``targetedSnapshotsRef``) goes down with it too.
  const lowerRowCounts = useCallback((countOf: (sessionId: string) => number | undefined) => {
    const lower = (row: InboxSession): InboxSession => {
      const count = countOf(row.session_id);
      return count !== undefined && row.unread_count > count ? { ...row, unread_count: count, unread: count > 0 } : row;
    };
    for (const [sessionId, snapshot] of targetedSnapshotsRef.current) {
      if (snapshot.row) targetedSnapshotsRef.current.set(sessionId, { row: lower(snapshot.row) });
    }
    setInboxSessions((prev) => {
      let changed = false;
      const next = prev.map((row) => {
        const lowered = lower(row);
        if (lowered !== row) changed = true;
        return lowered;
      });
      return changed ? next : prev;
    });
  }, []);

  const commitCategories = useCallback((next: Record<string, InboxCategory>) => {
    serverCategoriesRef.current = next;
    setCategoryBySession((prev) => (sameCategoryMap(prev, next) ? prev : next));
  }, []);

  const mergeRowCategories = useCallback((rows: readonly InboxSession[]) => {
    const incoming = extractRowCategories(rows);
    if (Object.keys(incoming).length === 0) return;
    commitCategories({ ...serverCategoriesRef.current, ...incoming });
  }, [commitCategories]);

  const mergeSessionCategory = useCallback(
    (sessionId: string, categories?: Record<string, InboxCategory>) => {
      const category = categories?.[sessionId];
      if (category === 'bot' || category === 'session') {
        commitCategories({ ...serverCategoriesRef.current, [sessionId]: category });
      }
    },
    [commitCategories],
  );

  const applyUnreadMap = useCallback((
    map: Record<string, number>,
    options?: {
      categories?: Record<string, InboxCategory>;
      marked?: readonly string[];
      firstLetters?: readonly InboxFirstLetter[];
    },
  ) => {
    const categories = options?.categories;
    const markedList = options?.marked;
    wholeUnreadAppliedRef.current = true;
    // Rows go down only with counts the server reported, never with a clear a write still owes.
    lowerRowCounts((sessionId) => map[sessionId] ?? 0);
    syncPendingRestores(map, markedList);
    const normalized: Record<string, number> = {};
    for (const [sessionId, count] of Object.entries(map)) {
      if ((count || 0) > 0) normalized[sessionId] = count;
    }
    serverUnreadRef.current = normalized;
    if (options?.firstLetters !== undefined) {
      serverFirstLettersRef.current = normalizeFirstLetters(options.firstLetters);
    }
    const normalizedCategories = normalizeCategoryMap(categories);
    if (normalizedCategories) {
      commitCategories({
        ...extractRowCategories(inboxSessionsRef.current),
        ...normalizedCategories,
      });
    }
    if (Array.isArray(markedList)) {
      const nextMarked = new Set<string>();
      for (const id of markedList) {
        if ((normalized[id] ?? 0) > 0) nextMarked.add(id);
      }
      serverMarkedUnreadRef.current = nextMarked;
    } else {
      for (const id of Array.from(serverMarkedUnreadRef.current)) {
        if (!(id in normalized)) serverMarkedUnreadRef.current.delete(id);
      }
    }
    const hadHold = heldAllRef.current !== null;
    heldAllRef.current = reconcileHoldWithServer(
      heldAllRef.current,
      normalized,
      ownedPendingReads(),
      serverMarkedUnreadRef.current,
      serverFirstLettersRef.current.map((item) => item.letter),
    );
    if (hadHold && heldAllRef.current === null) dismissHoldToast();
    syncProjectedUnread();
    setUnreadReassertEpoch((epoch) => epoch + 1);
    setUnreadLoaded(true);
    wholeUnreadOwedRef.current = false;
  }, [commitCategories, dismissHoldToast, lowerRowCounts, ownedPendingReads, syncPendingRestores, syncProjectedUnread]);

  const applyWholeUnreadRead = useCallback((
    read: WorkbenchSessionReadStamp,
    map: Record<string, number>,
    options?: {
      categories?: Record<string, InboxCategory>;
      marked?: readonly string[];
      firstLetters?: readonly InboxFirstLetter[];
    },
  ) => {
    committedWholeUnreadGenerationRef.current = Math.max(
      committedWholeUnreadGenerationRef.current,
      read.generation,
    );
    applyUnreadMap(map, options);
  }, [applyUnreadMap]);

  /** ``reported`` is false for optimistic clears/marks: a write the server may still
   *  refuse does not move the row's own count (``lowerRowCounts``) or ``serverUnreadRef``. */
  const applySessionUnread = useCallback((sessionId: string, count: number, reported = true, marked?: boolean) => {
    if (reported) {
      lowerRowCounts((id) => (id === sessionId ? count : undefined));
      if (count > 0) serverUnreadRef.current = { ...serverUnreadRef.current, [sessionId]: count };
      else if (sessionId in serverUnreadRef.current) {
        const next = { ...serverUnreadRef.current };
        delete next[sessionId];
        serverUnreadRef.current = next;
      }
      if (marked === true && count > 0) {
        serverMarkedUnreadRef.current.add(sessionId);
      } else if (marked === false || count <= 0) {
        serverMarkedUnreadRef.current.delete(sessionId);
      }
      const hadHold = heldAllRef.current !== null;
      heldAllRef.current = reconcileHoldWithServer(
        heldAllRef.current,
        serverUnreadRef.current,
        ownedPendingReads(),
        serverMarkedUnreadRef.current,
      );
      if (hadHold && heldAllRef.current === null) dismissHoldToast();
    }
    syncProjectedUnread();
  }, [dismissHoldToast, lowerRowCounts, ownedPendingReads, syncProjectedUnread]);

  const mergeTargetedSnapshots = useCallback((rows: InboxSession[]): InboxSession[] => {
    let next = rows;
    for (const [sessionId, snapshot] of targetedSnapshotsRef.current) {
      next = snapshot.row
        ? upsertSession(next, snapshot.row)
        : next.filter((row) => row.session_id !== sessionId);
    }
    return next;
  }, []);

  const acceptFeedRows = useCallback((
    read: WorkbenchSessionReadStamp,
    rows: InboxSession[],
    revalidateOmissions = false,
  ) => {
    const returnedIds = new Set(rows.map((row) => row.session_id));
    for (const row of rows) {
      const resource = `inbox-session:${row.session_id}`;
      readOwnershipRef.current.claimRead(read, resource);
      if (readOwnershipRef.current.isCurrent(read, resource)) {
        targetedSnapshotsRef.current.delete(row.session_id);
        targetedReadPendingRef.current.delete(row.session_id);
      }
    }
    if (!revalidateOmissions) return [];
    const omitted = new Set(
      Array.from(targetedSnapshotsRef.current.entries())
        .filter(([sessionId, snapshot]) => snapshot.row && !returnedIds.has(sessionId))
        .map(([sessionId]) => sessionId),
    );
    for (const sessionId of targetedReadInFlightRef.current) {
      if (!returnedIds.has(sessionId)) omitted.add(sessionId);
    }
    return Array.from(omitted);
  }, []);

  const hydrateOfflineFromLocalStore = useCallback(async (
    read: WorkbenchSessionReadStamp,
    principal: string | null,
    epoch: number,
  ) => {
    if (!principal || refusedByServerRef.current) return;
    const stored = await listLocalStoreSessions();
    if (
      stored.length === 0
      || refusedByServerRef.current
      || getLocalSnapshotPrincipal() !== principal
      || offlineFallbackEpochRef.current !== epoch
      || feedLoadedRef.current
      || !readOwnershipRef.current.isCurrent(read, 'inbox-feed')
    ) {
      return;
    }
    const candidates = stored
      .map((entry) => inboxSessionFromLocalStore(entry, unreadBySessionRef.current[entry.session.id] ?? 0))
      .filter((row): row is InboxSession => row !== null)
      .sort(byActivityDesc);
    if (candidates.length === 0) return;
    const existingIds = new Set(inboxSessionsRef.current.map((s) => s.session_id));
    if (existingIds.size === 0) {
      const firstPage = candidates.slice(0, PAGE_SIZE);
      for (const row of firstPage) {
        seededIdsRef.current.add(row.session_id);
        existingIds.add(row.session_id);
      }
      seededPrincipalRef.current = principal;
      inboxSessionsRef.current = firstPage;
      setInboxSessions(firstPage);
      mergeRowCategories(firstPage);
    }
    const hasMoreStored = candidates.some((row) => !existingIds.has(row.session_id));
    if (hasMoreStored && !serverCursorRef.current) {
      seededPrincipalRef.current ??= principal;
      applyNextCursor(OFFLINE_LOCAL_STORE_CURSOR);
    }
  }, [applyNextCursor, mergeRowCategories]);

  const refresh = useCallback(async function refresh() {
    if (broadReadInFlightRef.current || cursorReadsInFlightRef.current > 0) {
      queueRefreshIntent();
      return;
    }
    broadReadInFlightRef.current = true;
    refreshPendingRef.current = false;
    reconcilePendingRef.current = false;
    const read = readOwnershipRef.current.beginRead(['inbox-feed', 'inbox-unread', 'inbox-feed-refresh']);
    wholeUnreadReadsInFlightRef.current.add(read);
    const loadingGeneration = ++refreshLoadingGenerationRef.current;
    const retryAfterInvalidation = () => {
      const invalidatedByMutation = !readOwnershipRef.current.isMutationCurrent(read, 'inbox-feed');
      const supersededByCursorRead =
        (readOwnershipRef.current.latestGeneration('inbox-feed-cursor') ?? 0) > read.generation;
      const supersededByRefresh =
        (readOwnershipRef.current.latestGeneration('inbox-feed-refresh') ?? 0) > read.generation;
      const supersededByReconcile =
        (readOwnershipRef.current.latestGeneration('inbox-feed-reconcile') ?? 0) > read.generation;
      if (
        (!invalidatedByMutation && !supersededByCursorRead) ||
        supersededByRefresh ||
        supersededByReconcile ||
        refreshPendingRef.current
      ) {
        return false;
      }
      queueRefreshIntent();
      return true;
    };
    setLoading(true);
    feedReadStarted();
    try {
      // A cached read went out less than its lifetime before it is handed over.
      const asOf = Date.now() - INBOX_READ_CACHE_TTL_MS;
      const result = await api.listInbox({
        platform: 'avibe',
        limit: PAGE_SIZE,
        // What the device has, while the read waits for its answer.
        onUnanswered: () => {
          feedUnansweredRef.current = true;
          flushFeedReadIntent();
          void hydrateOfflineFromLocalStore(read, getLocalSnapshotPrincipal(), offlineFallbackEpochRef.current);
        },
      });
      if (!result || !Array.isArray(result.sessions)) {
        throw new Error('Invalid Inbox response');
      }
      reconcileNativeNotifications(
        unreadMapForNativeReconcile(result.unread_by_session, result.marked_unread),
        nativeInboxReadAsOf(result, asOf),
      );
      const feedCurrent = readOwnershipRef.current.isCurrent(read, 'inbox-feed');
      if (!feedCurrent) {
        retryAfterInvalidation();
      } else {
        const snapshotsToRevalidate = acceptFeedRows(read, result.sessions, true);
        setInboxSessions(() => mergeTargetedSnapshots(result.sessions));
        mergeRowCategories(result.sessions);
        markFeedAuthoritative();
        applyNextCursor(result.next_cursor);
        for (const sessionId of snapshotsToRevalidate) reconcileSessionRef.current(sessionId);
      }
      if (readOwnershipRef.current.isCurrent(read, 'inbox-unread')) {
        applyWholeUnreadRead(read, result.unread_by_session ?? {}, {
          categories: result.category_by_session,
          marked: result.marked_unread,
          firstLetters: result.first_letters ?? [],
        });
      }
    } catch (err) {
      if (!retryAfterInvalidation()) {
        console.error('[inbox] refresh failed', err);
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          discardRevokedInboxRef.current();
        } else {
          feedReadFailed();
          void hydrateOfflineFromLocalStore(read, getLocalSnapshotPrincipal(), offlineFallbackEpochRef.current);
        }
      }
    } finally {
      if (refreshLoadingGenerationRef.current === loadingGeneration) setLoading(false);
      wholeUnreadReadsInFlightRef.current.delete(read);
      broadReadInFlightRef.current = false;
      feedUnansweredRef.current = false;
      flushFeedReadIntent();
    }
  }, [acceptFeedRows, api, applyNextCursor, applyWholeUnreadRead, feedReadFailed, feedReadStarted, flushFeedReadIntent, hydrateOfflineFromLocalStore, markFeedAuthoritative, mergeRowCategories, mergeTargetedSnapshots, queueRefreshIntent]);

  // One page of a "Load more" pursuit. Serialized with the broad reads like every
  // feed read, so a page waits for a refresh or reconcile to settle and then reads
  // on from the cursor that left.
  const loadNextPage = useCallback(async function loadNextPage() {
    const pursuit = loadMorePursuitRef.current;
    if (!pursuit) return;
    if (
      // What the device has is paged while a read of the whole feed still waits for its answer.
      !mayPageMeanwhile() && (
        broadReadInFlightRef.current ||
        refreshPendingRef.current ||
        reconcilePendingRef.current
      )
    ) {
      queueLoadMoreIntent();
      return;
    }
    // A page is already being read: its answer carries the pursuit on.
    if (cursorReadsInFlightRef.current > 0) return;
    loadMorePendingRef.current = false;
    const cursor = cursorRef.current;
    if (!cursor) {
      endLoadMore();
      return;
    }
    // Rows of the device take nothing from a read of the server that still waits for its answer.
    const read = cursor === OFFLINE_LOCAL_STORE_CURSOR
      ? null
      : readOwnershipRef.current.beginRead(['inbox-feed', 'inbox-feed-cursor']);
    const isCurrent = () => (read ? readOwnershipRef.current.isCurrent(read, 'inbox-feed') : cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR);
    const principalAtStart = getLocalSnapshotPrincipal();
    const epochAtStart = offlineFallbackEpochRef.current;
    cursorReadsInFlightRef.current += 1;
    let readAgain = false;
    const appendOfflinePage = async (preserveServerCursor: string | null): Promise<InboxSession[]> => {
      if (!principalAtStart || refusedByServerRef.current) return [];
      const stored = await listLocalStoreSessions();
      if (
        refusedByServerRef.current
        || getLocalSnapshotPrincipal() !== principalAtStart
        || offlineFallbackEpochRef.current !== epochAtStart
        || !isCurrent()
      ) {
        return [];
      }
      const loaded = new Set(inboxSessionsRef.current.map((row) => row.session_id));
      const remaining = stored
        .filter((entry) => !loaded.has(entry.session.id))
        .map((entry) => inboxSessionFromLocalStore(entry, unreadBySessionRef.current[entry.session.id] ?? 0))
        .filter((row): row is InboxSession => row !== null)
        .sort(byActivityDesc);
      if (remaining.length === 0) {
        if (!preserveServerCursor && cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR) {
          applyNextCursor(null);
        }
        return [];
      }
      const nextSlice = remaining.slice(0, PAGE_SIZE);
      for (const row of nextSlice) seededIdsRef.current.add(row.session_id);
      seededPrincipalRef.current = principalAtStart;
      setInboxSessions((prev) => mergeTargetedSnapshots(appendPage(prev, nextSlice)));
      mergeRowCategories(nextSlice);
      if (preserveServerCursor) {
        // Keep the live server cursor so the next Load-more retries the server first.
        applyNextCursor(preserveServerCursor);
      } else {
        applyNextCursor(remaining.length > PAGE_SIZE ? OFFLINE_LOCAL_STORE_CURSOR : null);
      }
      return nextSlice;
    };
    try {
      if (cursor === OFFLINE_LOCAL_STORE_CURSOR) {
        const added = await appendOfflinePage(null);
        pursuit.pages += 1;
        const shown = pursuit.goal === 'unread'
          ? added.some((row) => (unreadBySessionRef.current[row.session_id] ?? 0) > 0)
          : added.length > 0;
        readAgain = !shown && cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR && pursuit.pages < LOAD_MORE_MAX_PAGES;
        return;
      }
      if (!read) return;
      const asOf = Date.now() - INBOX_READ_CACHE_TTL_MS;
      // Unanswered, the next rows come from the device, and the next "more" asks the server again.
      const result = await api.listInbox({ platform: 'avibe', limit: PAGE_SIZE, before: cursor, unanswered: 'fail' });
      if (!result || !Array.isArray(result.sessions)) {
        throw new Error('Invalid Inbox page response');
      }
      reconcileNativeNotifications(
        unreadMapForNativeReconcile(result.unread_by_session, result.marked_unread),
        nativeInboxReadAsOf(result, asOf),
      );
      if (!readOwnershipRef.current.isCurrent(read, 'inbox-feed')) {
        readAgain = readOwnershipRef.current.isLatestRead(read);
        return;
      }
      const loaded = new Set(inboxSessionsRef.current.map((row) => row.session_id));
      const added = result.sessions.filter((row) => !loaded.has(row.session_id));
      acceptFeedRows(read, result.sessions);
      setInboxSessions((prev) => mergeTargetedSnapshots(appendPage(prev, result.sessions)));
      mergeRowCategories(result.sessions);
      applyNextCursor(result.next_cursor);
      pursuit.pages += 1;
      // The unread map covers every page, so whether a row shows on the Unread tab
      // is known the moment it arrives.
      const shown = pursuit.goal === 'unread'
        ? added.some((row) => (unreadBySessionRef.current[row.session_id] ?? 0) > 0)
        : added.length > 0;
      readAgain = !shown && result.next_cursor !== null && pursuit.pages < LOAD_MORE_MAX_PAGES;
    } catch (err) {
      readAgain = read !== null &&
        !readOwnershipRef.current.isCurrent(read, 'inbox-feed') &&
        readOwnershipRef.current.isLatestRead(read);
      if (!readAgain) {
        console.error('[inbox] load more failed', err);
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          discardRevokedInboxRef.current();
        } else {
          await appendOfflinePage(serverCursorRef.current ?? cursor);
        }
      }
    } finally {
      cursorReadsInFlightRef.current -= 1;
      // A click while this page was out started a pursuit of its own: carry that on.
      const current = loadMorePursuitRef.current;
      if (current && (current !== pursuit || readAgain)) queueLoadMoreIntent();
      else {
        if (current) endLoadMore();
        flushFeedReadIntent();
      }
    }
  }, [acceptFeedRows, api, applyNextCursor, endLoadMore, flushFeedReadIntent, mayPageMeanwhile, mergeRowCategories, mergeTargetedSnapshots, queueLoadMoreIntent]);

  const loadMore = useCallback(async (goal: InboxLoadMoreGoal = 'any') => {
    loadMorePursuitRef.current = { goal, pages: 0 };
    setLoadingMore(true);
    await loadNextPage();
  }, [loadNextPage]);

  const registerPendingRead = useCallback(
    (sessionId: string, cleared?: number): PendingRead => {
      // If this session was held by "Mark all read", drop it from the hold now so
      // the hold never writes it a second time when it later commits.
      if (heldAllRef.current?.entries.has(sessionId)) {
        heldAllRef.current = dropFromHold(heldAllRef.current, sessionId);
        if (heldAllRef.current === null) dismissHoldToast();
      }
      // Clear the count before the write, so the Inbox, the sidebar and the
      // badges show the read in the same frame. The clear is a mutation that has
      // started: a read of this session's count already in flight must not paint
      // it back (targeted reads are fenced here, whole maps by
      // ``syncPendingRestores``). A second write while one is out inherits the
      // count the first one cleared. Read from ``serverUnreadRef`` so committing
      // a held session still knows the real count to restore on failure.
      const earlier = pendingReadsRef.current.get(sessionId);
      const ownedEarlier = earlier && pendingReadOwns(sessionId, earlier) ? earlier : null;
      const restore = ownedEarlier
        ? ownedEarlier.restore
        : serverUnreadRef.current[sessionId] ?? unreadBySessionRef.current[sessionId] ?? 0;
      const restoreMarked = ownedEarlier
        ? ownedEarlier.restoreMarked
        : serverMarkedUnreadRef.current.has(sessionId);
      readOwnershipRef.current.acceptMutation(`inbox-unread-session:${sessionId}`);
      const operation = readOwnershipRef.current.beginRead(`inbox-mark-read:${sessionId}`);
      const pending: PendingRead = cleared !== undefined
        ? { kind: 'read', operation, restore, restoreMarked, cleared }
        : { kind: 'read', operation, restore, restoreMarked };
      pendingReadsRef.current.set(sessionId, pending);
      return pending;
    },
    [dismissHoldToast, pendingReadOwns],
  );

  const registerPendingUnread = useCallback(
    (sessionId: string): PendingRead => {
      const earlier = pendingReadsRef.current.get(sessionId);
      const ownedEarlier = earlier && pendingReadOwns(sessionId, earlier) ? earlier : null;
      const restore = ownedEarlier
        ? ownedEarlier.restore
        : serverUnreadRef.current[sessionId] ?? unreadBySessionRef.current[sessionId] ?? 0;
      const restoreMarked = ownedEarlier
        ? ownedEarlier.restoreMarked
        : serverMarkedUnreadRef.current.has(sessionId);
      readOwnershipRef.current.acceptMutation(`inbox-unread-session:${sessionId}`);
      const operation = readOwnershipRef.current.beginRead(`inbox-mark-unread:${sessionId}`);
      const pending: PendingRead = { kind: 'unread', operation, restore, restoreMarked };
      pendingReadsRef.current.set(sessionId, pending);
      return pending;
    },
    [pendingReadOwns],
  );

  const settlePendingRead = useCallback(
    async (
      sessionId: string,
      pending: PendingRead,
      untilMessageId?: string,
      seenRevisions?: readonly ShownRevisionEntry[],
    ): Promise<boolean> => {
      // Wait for any in-flight opposite-kind write (`unread`) on this session, even if
      // another `read` already arrived ahead of us, so the server never persists an earlier
      // mark-unread after a later mark-read. Same-kind reads without an unread stay concurrent.
      let slot = inFlightSessionWriteRef.current.get(sessionId);
      if (!slot) {
        slot = {};
        inFlightSessionWriteRef.current.set(sessionId, slot);
      }
      const priorOpposite = slot.unread;
      const prevSame = slot.read;
      let releaseWrite!: () => void;
      const done = new Promise<void>((resolve) => {
        releaseWrite = resolve;
      });
      const combined = prevSame ? Promise.all([prevSame, done]).then(() => undefined) : done;
      slot.read = combined;
      try {
        if (priorOpposite) {
          await priorOpposite;
          // If another write already superseded this one while waiting, skip the obsolete POST.
          if (pendingReadsRef.current.get(sessionId)?.operation !== pending.operation) {
            return false;
          }
        }
        // Clearing unread is best-effort, so a failure must not raise an error
        // toast. Reading a permitted session and mutating its unread state are
        // independent capabilities.
        const asOf = Date.now();
        const markOpts =
          seenRevisions && seenRevisions.length > 0
            ? { handleError: false, seenRevisions }
            : { handleError: false };
        const result = await api
          .markSessionRead(sessionId, untilMessageId, markOpts)
          .catch(() => null);
        // With handleError off, a 4xx/5xx resolves with the error body rather
        // than throwing; only the endpoint's success shape is an applied write.
        const applied = typeof result?.updated === 'number' || Boolean(result?.unread_by_session);
        // The response's map is the server's after this write, whatever this page
        // adopts of it below: the native App retires what it shows as read.
        if (applied) {
          reconcileNativeNotifications(
            unreadMapForNativeReconcile(result?.unread_by_session, result?.marked_unread),
            asOf,
          );
        }
        // A later *started* write for this session (a second mark-read, mark-unread, or a
        // read-changing event) took the count over when it started. Match by the
        // unique ``operation`` stamp (not object identity, since ``syncPendingRestores``
        // replaces the record immutably) and read ``current.restore`` for the latest count.
        const current = pendingReadsRef.current.get(sessionId);
        const latest = current?.operation === pending.operation;
        if (latest) pendingReadsRef.current.delete(sessionId);
        const owned = latest && pendingReadOwns(sessionId, current);
        if (!applied) {
          // Nothing was written, so the count this write cleared is still the
          // server's. Anything about the session since (an event, a later write)
          // already owns the count and stays.
          if (owned) applySessionUnread(sessionId, current.restore, true, current.restoreMarked);
          return false;
        }
        if (!owned || !result) {
          // If this serialized opposite-kind predecessor succeeded before a queued successor
          // sent its POST, update the successor's rollback baseline to match the persisted state.
          if (result && current && current.kind !== pending.kind && pendingReadOwns(sessionId, current)) {
            const nextRestore = result.unread_by_session
              ? (result.unread_by_session[sessionId] ?? 0)
              : 0;
            const nextRestoreMarked = Array.isArray(result.marked_unread)
              ? result.marked_unread.includes(sessionId)
              : false;
            pendingReadsRef.current.set(sessionId, {
              ...current,
              restore: nextRestore,
              restoreMarked: nextRestoreMarked,
            });
          }
          return true;
        }
        // The response carries the whole account map, but it describes the other
        // sessions only as of this write. It is adopted whole only if nothing has
        // changed or committed the whole map since this write began; otherwise
        // only this session's count, which nothing newer has touched, is merged.
        const wholeMapCurrent =
          readOwnershipRef.current.isMutationCurrent(pending.operation, 'inbox-unread')
          && committedWholeUnreadGenerationRef.current <= pending.operation.generation;
        // A successful write commits after every read that was already in flight,
        // even when one of those reads started later and returns last.
        readOwnershipRef.current.acceptMutation([
          'inbox-unread',
          `inbox-unread-session:${sessionId}`,
        ]);
        // The unread map is authoritative for badges; the card's unread styling
        // derives from it, so clearing here clears the dot without touching the
        // feed order (a read doesn't change last activity).
        const map = result.unread_by_session;
        if (map && wholeMapCurrent) {
          applyUnreadMap(map, {
            categories: result.category_by_session,
            marked: result.marked_unread,
          });
        } else if (map) {
          mergeSessionCategory(sessionId, result.category_by_session);
          const nextMarked = Array.isArray(result.marked_unread) ? result.marked_unread.includes(sessionId) : false;
          applySessionUnread(sessionId, map[sessionId] ?? 0, true, nextMarked);
        } else {
          mergeSessionCategory(sessionId, result.category_by_session);
          const remaining = current.cleared !== undefined ? Math.max(0, current.restore - current.cleared) : 0;
          applySessionUnread(sessionId, remaining, true, false);
        }
        return true;
      } finally {
        releaseWrite();
        const curSlot = inFlightSessionWriteRef.current.get(sessionId);
        if (curSlot && curSlot.read === combined) {
          delete curSlot.read;
          if (!curSlot.unread) inFlightSessionWriteRef.current.delete(sessionId);
        }
      }
    },
    [api, applySessionUnread, applyUnreadMap, mergeSessionCategory, pendingReadOwns],
  );

  const settlePendingUnread = useCallback(
    async (sessionId: string, pending: PendingRead): Promise<boolean> => {
      // Wait for any in-flight opposite-kind write (`read`) on this session, even if
      // another `unread` arrived ahead of us, so the server never persists an earlier
      // mark-read after a later mark-unread.
      let slot = inFlightSessionWriteRef.current.get(sessionId);
      if (!slot) {
        slot = {};
        inFlightSessionWriteRef.current.set(sessionId, slot);
      }
      const priorOpposite = slot.read;
      const prevSame = slot.unread;
      let releaseWrite!: () => void;
      const done = new Promise<void>((resolve) => {
        releaseWrite = resolve;
      });
      const combined = prevSame ? Promise.all([prevSame, done]).then(() => undefined) : done;
      slot.unread = combined;
      try {
        if (priorOpposite) {
          await priorOpposite;
          if (pendingReadsRef.current.get(sessionId)?.operation !== pending.operation) {
            return false;
          }
        }
        // Best-effort without error toast so an older instance returning 404 (or a
        // transient network fault) rolls back silently.
        const result = await api
          .markSessionUnread(sessionId, { handleError: false })
          .catch(() => null);
        const applied = typeof result?.updated === 'number' || Boolean(result?.unread_by_session);
        // Do NOT call reconcileNativeNotifications here: a marked-unread chat must never
        // keep or bring back a native notification.
        const current = pendingReadsRef.current.get(sessionId);
        const latest = current?.operation === pending.operation;
        if (latest) pendingReadsRef.current.delete(sessionId);
        const owned = latest && pendingReadOwns(sessionId, current);
        if (!applied) {
          if (owned) applySessionUnread(sessionId, current.restore, true, current.restoreMarked);
          return false;
        }
        if (!owned || !result) {
          // Mirror for unread -> read: update the queued successor's rollback baseline from
          // this predecessor's persisted response so a later failure restores the real state.
          if (result && current && current.kind !== pending.kind && pendingReadOwns(sessionId, current)) {
            const nextRestore = result.unread_by_session
              ? (result.unread_by_session[sessionId] ?? 0)
              : Math.max(current.restore, 1);
            const nextRestoreMarked = Array.isArray(result.marked_unread)
              ? result.marked_unread.includes(sessionId)
              : nextRestore > 0;
            pendingReadsRef.current.set(sessionId, {
              ...current,
              restore: nextRestore,
              restoreMarked: nextRestoreMarked,
            });
          }
          return true;
        }
        const wholeMapCurrent =
          readOwnershipRef.current.isMutationCurrent(pending.operation, 'inbox-unread')
          && committedWholeUnreadGenerationRef.current <= pending.operation.generation;
        readOwnershipRef.current.acceptMutation([
          'inbox-unread',
          `inbox-unread-session:${sessionId}`,
        ]);
        const map = result.unread_by_session;
        if (map && wholeMapCurrent) {
          applyUnreadMap(map, {
            categories: result.category_by_session,
            marked: result.marked_unread,
          });
        } else if (map) {
          mergeSessionCategory(sessionId, result.category_by_session);
          const nextCount = map[sessionId] ?? 0;
          const nextMarked = Array.isArray(result.marked_unread)
            ? result.marked_unread.includes(sessionId)
            : nextCount > 0;
          applySessionUnread(sessionId, nextCount, true, nextMarked);
        } else {
          mergeSessionCategory(sessionId, result.category_by_session);
          applySessionUnread(sessionId, Math.max(current.restore, 1), true, true);
        }
        return true;
      } finally {
        releaseWrite();
        const curSlot = inFlightSessionWriteRef.current.get(sessionId);
        if (curSlot && curSlot.unread === combined) {
          delete curSlot.unread;
          if (!curSlot.read) inFlightSessionWriteRef.current.delete(sessionId);
        }
      }
    },
    [api, applySessionUnread, applyUnreadMap, mergeSessionCategory, pendingReadOwns],
  );

  const markRead = useCallback(
    async (
      sessionId: string,
      untilMessageId?: string,
      seenRevisions?: readonly ShownRevisionEntry[],
    ) => {
      const pending = registerPendingRead(sessionId);
      applySessionUnread(sessionId, 0, false);
      return settlePendingRead(sessionId, pending, untilMessageId, seenRevisions);
    },
    [applySessionUnread, registerPendingRead, settlePendingRead],
  );

  const markUnread = useCallback(
    async (sessionId: string): Promise<boolean> => {
      // Trap 1: during the 6 s "Mark all read" hold, a chat that is in the hold is
      // still unread on the server — drop it from the hold without writing.
      if (heldAllRef.current?.entries.has(sessionId)) {
        heldAllRef.current = dropFromHold(heldAllRef.current, sessionId);
        if (heldAllRef.current === null) dismissHoldToast();
        syncProjectedUnread();
        return true;
      }
      const pending = registerPendingUnread(sessionId);
      syncProjectedUnread();
      return settlePendingUnread(sessionId, pending);
    },
    [dismissHoldToast, registerPendingUnread, settlePendingUnread, syncProjectedUnread],
  );

  const undoMarkAllRead = useCallback((token: number) => {
    if (heldAllRef.current?.token !== token) return;
    clearHoldTimer();
    holdToastDismissRef.current = null;
    heldAllRef.current = null;
    syncProjectedUnread();
  }, [clearHoldTimer, syncProjectedUnread]);

  const commitMarkAllRead = useCallback((expectedToken?: number) => {
    const held = heldAllRef.current;
    if (!held) return;
    if (expectedToken !== undefined && held.token !== expectedToken) return;
    heldAllRef.current = null;
    dismissHoldToast();
    const items = collectHeldCommits(held);
    const heldLetters = held.firstLetters ? Array.from(held.firstLetters) : [];
    // Register every commit's PendingRead synchronously before projecting once so
    // bounded commits transition seamlessly from held -> in-flight with zero flicker
    // to 0 or back up to the server count.
    const registered = items.map((item) => ({
      item,
      pending: registerPendingRead(item.sessionId, item.untilMessageId ? item.cleared : undefined),
    }));
    for (const letterId of heldLetters) {
      pendingSeenLettersRef.current.add(letterId);
    }
    syncProjectedUnread();
    for (const { item, pending } of registered) {
      void settlePendingRead(item.sessionId, pending, item.untilMessageId);
    }
    for (const letterId of heldLetters) {
      void seenThread(letterId)
        .then(() => {
          serverFirstLettersRef.current = serverFirstLettersRef.current.filter((item) => item.letter !== letterId);
        })
        .catch(() => undefined)
        .finally(() => {
          pendingSeenLettersRef.current.delete(letterId);
          syncProjectedUnread();
        });
    }
  }, [dismissHoldToast, registerPendingRead, settlePendingRead, syncProjectedUnread]);

  const markAllRead = useCallback(() => {
    const previewMessageIds = new Map<string, string | undefined>();
    for (const row of inboxSessionsRef.current) {
      const serverCount = serverUnreadRef.current[row.session_id] ?? 0;
      const isMarked = serverMarkedUnreadRef.current.has(row.session_id) || markedUnreadRef.current.has(row.session_id);
      // A stale row's preview_message_id predates the newest unread reply; treat
      // it as unloaded so Mark all read never leaves that newer reply behind.
      const untilId = inboxRowStale(row, serverCount, isMarked) ? undefined : (row.preview_message_id || undefined);
      previewMessageIds.set(row.session_id, untilId);
    }
    const nextToken = holdTokenRef.current + 1;
    const nextHold = startOrJoinMarkAllHold(
      heldAllRef.current,
      nextToken,
      serverUnreadRef.current,
      previewMessageIds,
      ownedPendingReads(),
      serverMarkedUnreadRef.current,
      serverFirstLettersRef.current.map((item) => item.letter),
      pendingSeenLettersRef.current,
    );
    if (!nextHold) return;
    holdTokenRef.current = nextToken;
    heldAllRef.current = nextHold;
    syncProjectedUnread();
    clearHoldTimer();
    if (toastContext) {
      const dismiss = toastContext.showToast(
        i18n.t('workbench.inbox.allMarkedRead'),
        'success',
        { label: i18n.t('common.undo'), onClick: () => undoMarkAllRead(nextToken) },
        {
          replaceKey: MARK_ALL_TOAST_KEY,
          onDismiss: () => commitMarkAllRead(nextToken),
        },
      );
      holdToastDismissRef.current = typeof dismiss === 'function' ? dismiss : null;
    } else {
      holdFallbackTimerRef.current = window.setTimeout(() => {
        holdFallbackTimerRef.current = null;
        commitMarkAllRead(nextToken);
      }, MARK_ALL_HOLD_MS);
    }
  }, [clearHoldTimer, commitMarkAllRead, ownedPendingReads, syncProjectedUnread, toastContext, undoMarkAllRead]);

  // Leaving by closing/unmounting the app marks nothing (no pagehide/unload commit).
  useEffect(() => () => {
    clearHoldTimer();
    heldAllRef.current = null;
    holdToastDismissRef.current = null;
  }, [clearHoldTimer]);

  // Resume reconcile: re-read the feed WITHOUT collapsing pagination. A
  // visibility/online resume can fire after the user has loaded several pages;
  // a plain first-page refresh() would drop every row past page 1 and reset the
  // cursor. Re-read enough rows to cover what's loaded (capped at the API's
  // 100-row max) and merge in place so existing rows update and any sessions
  // that arrived during the gap surface at top. No loading flag — the user
  // already has content; this is a silent catch-up.
  const reconcile = useCallback(async () => {
    if (
      broadReadInFlightRef.current ||
      cursorReadsInFlightRef.current > 0 ||
      refreshPendingRef.current
    ) {
      queueReconcileIntent();
      return;
    }
    broadReadInFlightRef.current = true;
    reconcilePendingRef.current = false;
    const read = readOwnershipRef.current.beginRead(['inbox-feed', 'inbox-unread', 'inbox-feed-reconcile']);
    wholeUnreadReadsInFlightRef.current.add(read);
    const retryAfterInvalidation = () => {
      const invalidatedByMutation = !readOwnershipRef.current.isMutationCurrent(read, 'inbox-feed');
      const supersededByCursorRead =
        (readOwnershipRef.current.latestGeneration('inbox-feed-cursor') ?? 0) > read.generation;
      const supersededByReconcileRead =
        (readOwnershipRef.current.latestGeneration('inbox-feed-reconcile') ?? 0) > read.generation;
      const supersededByRefresh =
        (readOwnershipRef.current.latestGeneration('inbox-feed-refresh') ?? 0) > read.generation;
      if (
        (!invalidatedByMutation && !supersededByCursorRead) ||
        supersededByRefresh ||
        supersededByReconcileRead ||
        reconcilePendingRef.current
      ) {
        return false;
      }
      queueReconcileIntent();
      return true;
    };
    // Snapshot loaded ids up front: sizes the re-read window, and lets us tell
    // afterward whether the read overlapped what we already had (cursor note).
    const loadedIds = new Set(inboxSessionsRef.current.map((s) => s.session_id));
    const limit = Math.min(Math.max(loadedIds.size, PAGE_SIZE), 100);
    feedReadStarted();
    try {
      const asOf = Date.now();
      const result = await api.listInbox({
        platform: 'avibe',
        limit,
        cache: false,
        quiet: true,
        onUnanswered: () => {
          reconcileUnansweredRef.current = true;
          flushFeedReadIntent();
        },
      });
      if (!result || !Array.isArray(result.sessions)) {
        throw new Error('Invalid Inbox reconcile response');
      }
      reconcileNativeNotifications(
        unreadMapForNativeReconcile(result.unread_by_session, result.marked_unread),
        nativeInboxReadAsOf(result, asOf),
      );
      const feedCurrent = readOwnershipRef.current.isCurrent(read, 'inbox-feed');
      const supersededByCursorRead =
        (readOwnershipRef.current.latestGeneration('inbox-feed-cursor') ?? 0) > read.generation;
      const supersededByReconcileRead =
        (readOwnershipRef.current.latestGeneration('inbox-feed-reconcile') ?? 0) > read.generation;
      if (!feedCurrent || supersededByCursorRead || supersededByReconcileRead) {
        retryAfterInvalidation();
      } else {
        const snapshotsToRevalidate = acceptFeedRows(read, result.sessions, true);
        // The read is the server's whole answer for every row that sorts above its
        // last one, or for all of them when there is no further page. A loaded row
        // in that range that the answer leaves out is one this reader may no longer
        // see — a removed Bot's Session (docs/plans/bots.md D1), say, while the
        // stream was down — so it goes, with no event needed to say so. Rows below
        // that edge were not re-read and stay.
        const edge = result.sessions.at(-1);
        const reread = (row: InboxSession) =>
          result.next_cursor === null || (edge !== undefined && byActivityDesc(row, edge) < 0);
        // Rows painted from the local snapshot were never confirmed by the server,
        // so one this answer leaves out goes wherever it sorts.
        const seededIds = new Set(seededIdsRef.current);
        // A window that only ever held snapshot rows has no cursor of its own (the
        // snapshot does not carry one), so its first live answer supplies it.
        const hadLiveWindow = feedCommittedRef.current;
        markFeedAuthoritative();
        setInboxSessions((prev) => {
          const incoming = new Map(result.sessions.map((s) => [s.session_id, s]));
          const merged = prev
            .filter((s) => incoming.has(s.session_id) || (!reread(s) && !seededIds.has(s.session_id)))
            .map((s) => incoming.get(s.session_id) ?? s);
          const have = new Set(prev.map((s) => s.session_id));
          for (const s of result.sessions) if (!have.has(s.session_id)) merged.push(s);
          merged.sort(byActivityDesc);
          return mergeTargetedSnapshots(merged);
        });
        mergeRowCategories(result.sessions);
        for (const sessionId of snapshotsToRevalidate) reconcileSessionRef.current(sessionId);
        // Cursor: the loaded feed is always a contiguous run from the top, and
        // this reads the newest `limit` rows. If the read shares ANY row with what
        // we had (overlap), the two runs are contiguous — no gap below the read —
        // so the existing cursor still marks the boundary; leave it untouched
        // (this is what stops a >100-row exhausted feed from resurrecting a
        // duplicate-page "Load more"). If the read is ENTIRELY new rows (no
        // overlap), gap arrivals outnumbered the window and there are unseen rows
        // between this read and the old feed — adopt result.next_cursor so "Load
        // more" can page through them (loadMore dedupes the overlap).
        const overlap = result.sessions.some((s) => loadedIds.has(s.session_id));
        if (!overlap || !hadLiveWindow || seededIds.size > 0 || cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR) {
          applyNextCursor(result.next_cursor);
        }
      }
      if (readOwnershipRef.current.isCurrent(read, 'inbox-unread')) {
        applyWholeUnreadRead(read, result.unread_by_session ?? {}, {
          categories: result.category_by_session,
          marked: result.marked_unread,
          firstLetters: result.first_letters ?? [],
        });
      }
    } catch (err) {
      if (!retryAfterInvalidation()) {
        console.error('[inbox] reconcile failed', err);
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          discardRevokedInboxRef.current();
        } else {
          feedReadFailed();
          void hydrateOfflineFromLocalStore(read, getLocalSnapshotPrincipal(), offlineFallbackEpochRef.current);
        }
      }
    } finally {
      wholeUnreadReadsInFlightRef.current.delete(read);
      broadReadInFlightRef.current = false;
      reconcileUnansweredRef.current = false;
      flushFeedReadIntent();
    }
  }, [acceptFeedRows, api, applyNextCursor, applyWholeUnreadRead, feedReadFailed, feedReadStarted, flushFeedReadIntent, hydrateOfflineFromLocalStore, markFeedAuthoritative, mergeRowCategories, mergeTargetedSnapshots, queueReconcileIntent]);

  // Counts-only read for routes that render no feed. Same endpoint and the same
  // pagination-independent unread map as refresh()/reconcile(), with the row
  // window collapsed to the smallest the API accepts — it claims only the unread
  // resource, discards the row it is handed, and never touches the feed or the
  // cursor, so activating the feed later still starts from a real first page.
  // Pass `countsOnly: true` alongside `limit: 1` so servers supporting
  // `counts_only=1` skip feed-row materialization while older servers still
  // answer cleanly with a 1-row page.
  const refreshUnread = useCallback(async function refreshUnread(backgroundPush = false) {
    if (unreadReadInFlightRef.current) {
      unreadReadPendingRef.current = true;
      return;
    }
    unreadReadInFlightRef.current = true;
    // A mid-flight mutation invalidates this response, and unlike the feed path
    // nothing else is queued to replace it: the ``inbox.session.updated`` handler
    // merges one session's count and never claims an authoritative whole map, so
    // silently discarding would leave every other session's count — and the
    // favicon/PWA badge — missing until some later focus or reconnect. Re-read,
    // exactly as ``refresh`` does. A newer read of the same resource is a
    // different case: it owns the map now and will apply its own, so stepping
    // aside is correct and keeps this terminating.
    const staleReadNeedsReread = (read: WorkbenchSessionReadStamp) =>
      !readOwnershipRef.current.isMutationCurrent(read, 'inbox-unread') &&
      (readOwnershipRef.current.latestGeneration('inbox-unread') ?? 0) <= read.generation;
    try {
      do {
        unreadReadPendingRef.current = false;
        const read = readOwnershipRef.current.beginRead(['inbox-unread']);
        wholeUnreadReadsInFlightRef.current.add(read);
        try {
          const asOf = Date.now();
          const result = await api.listInbox({
            platform: 'avibe',
            limit: 1,
            countsOnly: true,
            cache: false,
            quiet: true,
            backgroundPush,
          });
          if (
            !result
            || typeof result.unread_by_session !== 'object'
            || result.unread_by_session === null
            || Array.isArray(result.unread_by_session)
          ) {
            throw new Error('Invalid Inbox unread response');
          }
          reconcileNativeNotifications(
            unreadMapForNativeReconcile(result.unread_by_session, result.marked_unread),
            nativeInboxReadAsOf(result, asOf),
          );
          if (readOwnershipRef.current.isCurrent(read, 'inbox-unread')) {
            applyWholeUnreadRead(read, result.unread_by_session, {
              categories: result.category_by_session,
              marked: result.marked_unread,
              firstLetters: result.first_letters ?? [],
            });
          } else if (staleReadNeedsReread(read)) {
            unreadReadPendingRef.current = true;
          }
        } catch (err) {
          if (staleReadNeedsReread(read)) {
            unreadReadPendingRef.current = true;
          } else {
            console.error('[inbox] refreshUnread failed', err);
            if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
              discardRevokedInboxRef.current();
            }
          }
        } finally {
          wholeUnreadReadsInFlightRef.current.delete(read);
        }
      } while (unreadReadPendingRef.current);
    } finally {
      unreadReadInFlightRef.current = false;
    }
  }, [api, applyWholeUnreadRead]);

  // Same rule as the projects tree: a reconnect is revalidation and may wait for
  // a consumer, but an authorization change is invalidation and cannot. The feed's
  // resumption path merges rather than replaces — ``reconcile`` deliberately keeps
  // rows the response omitted — so rows loaded before the change would survive the
  // trip back, and a failed reconcile would keep them indefinitely. Drop them and
  // reset ``initialFetched`` so the next feed consumer takes the authoritative
  // page-one path instead.
  //
  // The unread map is deliberately NOT dropped here: the counts read that follows
  // replaces it whole, and blanking it first would clear a badge the push service
  // worker may legitimately own while this document was never authoritative (the
  // ``unreadLoaded`` invariant). A count is a number for a session id the user
  // already had; a feed row is its title and preview.
  const discardAuthorizedFeed = useCallback(() => {
    const cachedSessionIds = new Set([
      ...inboxSessionsRef.current.map((row) => row.session_id),
      ...targetedSnapshotsRef.current.keys(),
      ...targetedReadInFlightRef.current,
    ]);
    // Fence the reads already in flight: a response that left the server before
    // the change must not repopulate what we are dropping.
    readOwnershipRef.current.acceptMutation([
      'inbox-feed',
      ...[...cachedSessionIds].map((sessionId) => `inbox-session:${sessionId}`),
    ]);
    initialFetched.current = false;
    inboxSessionsRef.current = [];
    // The snapshot was taken under the old scope: never paint it after this.
    offlineFallbackEpochRef.current += 1;
    seededIdsRef.current.clear();
    seededPrincipalRef.current = null;
    feedCommittedRef.current = true;
    // The next reader's feed is unread: its consumers wait for its first answer.
    feedLoadedRef.current = false;
    setFeedStatusTracked('pending');
    targetedSnapshotsRef.current.clear();
    targetedReadPendingRef.current.clear();
    setInboxSessions([]);
    applyNextCursor(null);
  }, [applyNextCursor, setFeedStatusTracked]);

  const discardRevokedInbox = useCallback(() => {
    refusedByServerRef.current = true;
    heldAllRef.current = null;
    dismissHoldToast();
    pendingReadsRef.current.clear();
    pendingSeenLettersRef.current.clear();
    serverUnreadRef.current = {};
    serverFirstLettersRef.current = [];
    serverMarkedUnreadRef.current = new Set();
    commitCategories({});
    syncProjectedUnread();
    setUnreadLoaded(false);
    discardAuthorizedFeed();
    setFeedStatusTracked('failed');
  }, [commitCategories, discardAuthorizedFeed, dismissHoldToast, setFeedStatusTracked, syncProjectedUnread]);

  // Targeted reconcile for one session (contract A6 foreground restore): fetch
  // that exact session by id and upsert its card, so a restored session
  // reappears even when its activity sorts past the windowed reconcile()'s
  // newest-N rows. The response still carries the pagination-independent
  // whole-account unread map, but this read owns only this session's count.
  // Never touches the cursor or replaces unrelated unread state.
  const reconcileSession = useCallback(
    async (sessionId: string): Promise<boolean> => {
      if (targetedReadInFlightRef.current.has(sessionId)) {
        targetedReadPendingRef.current.add(sessionId);
        return true;
      }
      targetedReadInFlightRef.current.add(sessionId);
      // Whether the last read answered (the row is current, or gone); false after a failure.
      let landed = true;
      try {
        while (true) {
          targetedReadPendingRef.current.delete(sessionId);
          // The demand gate belongs HERE rather than at the events that call this:
          // every trigger of a request-backed revalidation would otherwise have to
          // remember it, and this provider has more triggers than guards. With no
          // feed consumer the card this upserts is not rendered and the next
          // activation reconciles the window anyway — the same argument that lets a
          // queued feed intent be dropped. What is NOT droppable is the other half
          // of this read: it owns this session's unread count, which every route
          // badges. So declining hands the whole-account map the debt instead of
          // dropping the obligation with the request, and a burst of foreground
          // restores costs one coalesced counts read instead of one targeted read
          // each.
          //
          // Asked per REQUEST rather than on the way in, because this is a loop:
          // an entry gate answers for the pass that queued a retry, and the retry
          // runs later — after the navigation that removed the card it upserts.
          if (!isFeedActive()) {
            oweWholeUnread();
            return landed;
          }
          const sessionResource = `inbox-session:${sessionId}`;
          const unreadResource = `inbox-unread-session:${sessionId}`;
          const read = readOwnershipRef.current.beginRead([sessionResource, unreadResource]);
          try {
            const asOf = Date.now();
            const result = await api.listInbox({
              platform: 'avibe',
              onlySession: sessionId,
              limit: 1,
              cache: false,
              quiet: true,
            });
            if (!result || !Array.isArray(result.sessions)) {
              throw new Error('Invalid Inbox session response');
            }
            reconcileNativeNotifications(
              unreadMapForNativeReconcile(result.unread_by_session, result.marked_unread),
              nativeInboxReadAsOf(result, asOf),
            );
            const supersededByPendingIntent = targetedReadPendingRef.current.has(sessionId);
            const row = result.sessions.find((s) => s.session_id === sessionId);
            if (
              !supersededByPendingIntent &&
              readOwnershipRef.current.isCurrent(read, sessionResource)
            ) {
              targetedSnapshotsRef.current.set(sessionId, { row: row ?? null });
              setInboxSessions((prev) =>
                row
                  ? upsertSession(prev, row)
                  : prev.filter((candidate) => candidate.session_id !== sessionId),
              );
              if (row) mergeRowCategories([row]);
            }
            const newerCommittedWholeUnread =
              committedWholeUnreadGenerationRef.current > read.generation;
            if (
              !supersededByPendingIntent &&
              readOwnershipRef.current.isCurrent(read, unreadResource) &&
              readOwnershipRef.current.isMutationCurrent(read, 'inbox-unread-all') &&
              !newerCommittedWholeUnread
            ) {
              mergeSessionCategory(sessionId, result.category_by_session);
              const marked = Array.isArray(result.marked_unread)
                ? result.marked_unread.includes(sessionId)
                : undefined;
              applySessionUnread(sessionId, result.unread_by_session?.[sessionId] ?? 0, true, marked);
            }
            landed = true;
          } catch (err) {
            landed = false;
            console.error('[inbox] reconcileSession failed', err);
            if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
              discardRevokedInboxRef.current();
              return false;
            }
          }
          if (!targetedReadPendingRef.current.has(sessionId)) return landed;
        }
      } finally {
        targetedReadInFlightRef.current.delete(sessionId);
      }
    },
    [api, applySessionUnread, isFeedActive, mergeRowCategories, mergeSessionCategory, oweWholeUnread],
  );
  useLayoutEffect(() => {
    discardRevokedInboxRef.current = discardRevokedInbox;
  }, [discardRevokedInbox]);
  settleWholeUnreadRef.current = settleWholeUnread;
  unreadReadRunnerRef.current = () => void refreshUnread();
  refreshRunnerRef.current = () => void refresh();
  reconcileRunnerRef.current = () => void reconcile();
  loadMoreRunnerRef.current = () => void loadNextPage();
  reconcileSessionRef.current = (sessionId) => void reconcileSession(sessionId);

  // The feed's first read waits for a consumer that renders it. ``feedActive`` is
  // state, so it flips one render after the activation and this effect is what
  // runs the read — both for a workbench document's first paint and for a later
  // /admin → /chat navigation, which finds ``initialFetched`` still false and
  // loads page one exactly as a direct load would.
  //
  // First read loads page one; every later rerun reconciles the loaded window
  // instead when an ``api`` identity change rebuilds the value — so a non-resume
  // rerun never collapses a multi-page feed back to page one. The broker fans
  // events out live with no replay (sse_broker.py ``/api/events``), so anything
  // missed while the socket was down must be re-read; plain HTTP, independent of
  // whether the SSE stream itself comes back up.
  //
  // One owner for that choice, because activation is not its only caller: an
  // authorization change re-reads for an active consumer too, and it drops the
  // window first — so the answer comes from the cache as it is at that moment
  // rather than from which event asked.
  const readFeedForActiveConsumer = useCallback(() => {
    if (!initialFetched.current) {
      initialFetched.current = true;
      void refresh();
      return;
    }
    void reconcile();
  }, [reconcile, refresh]);

  useEffect(() => {
    if (!feedActive) return;
    readFeedForActiveConsumer();
  }, [feedActive, readFeedForActiveConsumer]);

  // A shown row whose unread count moved past its own (``inboxRowStale``) carries
  // an older message's preview: read that row again. Once per row and count, so a
  // row the server answers the same way is not read in a loop.
  const staleRereadRef = useRef(new Map<string, number>());
  useEffect(() => {
    if (!feedActive) return;
    for (const row of inboxSessions) {
      const count = serverUnreadRef.current[row.session_id] ?? unreadBySession[row.session_id] ?? 0;
      const marked = serverMarkedUnreadRef.current.has(row.session_id) || markedUnreadRef.current.has(row.session_id);
      if (!inboxRowStale(row, count, marked)) {
        staleRereadRef.current.delete(row.session_id);
        continue;
      }
      if (staleRereadRef.current.get(row.session_id) === count) continue;
      staleRereadRef.current.set(row.session_id, count);
      // A failed read may be tried again by the next change; the reconnect's
      // reconcile replaces the row in any case.
      void reconcileSession(row.session_id).then((landed) => {
        if (!landed && staleRereadRef.current.get(row.session_id) === count) staleRereadRef.current.delete(row.session_id);
      });
    }
  }, [feedActive, inboxSessions, unreadBySession, reconcileSession]);

  // The badges are shell-wide, so the unread map is loaded on every route — but on
  // a route with no feed consumer, only the map. The decision itself belongs to
  // ``settleWholeUnread``, which every producer of the debt also calls; this effect
  // adds the two moments no producer of the debt can observe. Mount is one: it is
  // the first time the map is owed. A change in DEMAND is the other, and it is not
  // the same event as the debt being owed — it changes WHICH read can pay, so a
  // debt whose payer failed is re-tested by the route the user moved to rather than
  // by a retry. Nothing else would notice it, because the refcount function has
  // stable identity by design. ``isFeedActive()`` is then read synchronously inside
  // the settle rather than from ``feedActive`` here, because consumers activate in
  // their own effects, which React runs before this one.
  //
  // The debt itself is deliberately NOT a dependency, and that is the round-8 rule
  // rather than an optimization: re-running on the level would re-enter on the very
  // thing a failed pass leaves behind, so it would never terminate. A demand edge is
  // an event, so it re-enters a bounded number of times — once per navigation.
  useEffect(() => {
    settleWholeUnread();
  }, [feedActive, settleWholeUnread]);

  useEffect(() => {
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        // A permission change invalidates whatever is loaded. Demand decides only
        // whether a replacement READ follows — never whether the voided cache is
        // dropped, which is why the drop cannot sit in the no-consumer branch.
        // With a consumer this used to merely re-read, and ``reconcile``
        // deliberately KEEPS the rows a response omits, so revoked titles and
        // previews survived a slow read and outlived a failed one entirely. Worse,
        // the replacement is queued when a read is already in flight, and the
        // demand gate in ``flushFeedReadIntent`` drops it if the last consumer
        // leaves first — leaving the pre-change response free to repopulate rows
        // the change had voided, with nothing left to correct them.
        //
        // No committed whole map describes the new scope, so owe one rather than
        // naming the read that pays it: with a feed consumer the read below
        // carries it, without one the counts effect runs on this very state
        // change, and if that read is later dropped or fails the debt is still
        // outstanding when the last consumer leaves. Owing also fences the
        // pre-change counts read that may be in flight — which is the whole reason
        // that fence lives with the debt and not at this call site.
        heldAllRef.current = null;
        dismissHoldToast();
        syncProjectedUnread();
        oweWholeUnread();
        discardAuthorizedFeed();
        // Dropping the window is also what makes this the authoritative page-one
        // read rather than a reconcile onto rows that are no longer there.
        if (isFeedActive()) readFeedForActiveConsumer();
      },
      // The Bot roster decides which Sessions this reader may see: removing a Bot
      // hides its Session and setting it again brings it back (bots.md D1), with
      // no Inbox event of its own. The server owns that answer, so read it again
      // rather than reclassify locally. Owing the whole map does exactly that: it
      // fences the reads already in flight, and the read that pays it is the
      // window's reconcile while the feed is shown (which drops rows the server
      // no longer returns) or the counts read while it is not.
      onBotsChanged: () => {
        oweWholeUnread();
      },
      // A stranger's first letter arrives, is seen, or is added/blocked -> refresh counts & rows.
      onFriendsUpdated: () => {
        oweWholeUnread();
      },
      onInboxSessionUpdated: (row) => {
        targetedSnapshotsRef.current.delete(row.session_id);
        acceptSessionMutation(row.session_id);
        setInboxSessions((prev) => upsertSession(prev, row));
        mergeRowCategories([row]);
        if (row.unread_count > 0) {
          serverUnreadRef.current = { ...serverUnreadRef.current, [row.session_id]: row.unread_count };
          // A real unread reply arrived in this session, replacing any manual mark-unread.
          serverMarkedUnreadRef.current.delete(row.session_id);
        } else if (row.session_id in serverUnreadRef.current) {
          const next = { ...serverUnreadRef.current };
          delete next[row.session_id];
          serverUnreadRef.current = next;
          serverMarkedUnreadRef.current.delete(row.session_id);
        }
        const hadHold = heldAllRef.current !== null;
        heldAllRef.current = reconcileHoldWithServer(
          heldAllRef.current,
          serverUnreadRef.current,
          ownedPendingReads(),
          serverMarkedUnreadRef.current,
        );
        if (hadHold && heldAllRef.current === null) dismissHoldToast();
        syncProjectedUnread();
      },
      onMessageNew: seenChats.hear,
      onMessageUpdated: seenChats.hear,
      onInboxUnreadChanged: (data) => {
        if (data?.unread_by_session) {
          // The event IS the newest whole map: fence the reads in flight, then adopt it.
          // Include the session slice when the event names one, so an in-flight
          // mark-read for that session cannot merge its older count over this map.
          if (data.session_id) {
            readOwnershipRef.current.acceptMutation([
              'inbox-unread',
              'inbox-unread-all',
              `inbox-unread-session:${data.session_id}`,
            ]);
          } else {
            acceptUnreadMutation();
          }
          applyUnreadMap(data.unread_by_session, {
            categories: data.category_by_session,
            marked: data.marked_unread,
          });
          return;
        }
        // The counts changed and the event did not say how, so nothing here can
        // adopt a map: owe one, which invalidates the reads that started before the
        // change and would otherwise settle the debt with pre-change counts.
        oweWholeUnread();
      },
      onSessionActivity: (data) => {
        // Contract A6: react to visibility/scope changes carried on the event.
        // background ⇒ drop the card (like an archive); foreground ⇒ fetch that
        // exact session and upsert its card so it reappears even if it sorts past
        // the reconcile window; no visibility ⇒ no-op except an explicit archive.
        // See lib/inboxActivity.
        const action = sessionActivityInboxAction(data);
        if (action === 'reconcile') {
          targetedSnapshotsRef.current.delete(data.session_id);
          acceptSessionMutation(data.session_id);
          void reconcileSession(data.session_id);
          return;
        }
        if (action === 'ignore') return;
        targetedSnapshotsRef.current.delete(data.session_id);
        acceptSessionMutation(data.session_id);
        // action === 'drop': remove the card + its unread live, instead of
        // waiting for the next reconnect/refresh to filter it.
        setInboxSessions((prev) => prev.filter((s) => s.session_id !== data.session_id));
        if (data.session_id in serverUnreadRef.current) {
          const next = { ...serverUnreadRef.current };
          delete next[data.session_id];
          serverUnreadRef.current = next;
        }
        serverMarkedUnreadRef.current.delete(data.session_id);
        const hadHold = heldAllRef.current !== null;
        heldAllRef.current = dropFromHold(heldAllRef.current, data.session_id);
        if (hadHold && heldAllRef.current === null) dismissHoldToast();
        syncProjectedUnread();
      },
      // A live stream is reaching us again, so anything it missed has to come
      // from durable storage. This is the recovery for every gap, including the
      // OS suspending us: a backgrounded mobile PWA has its page frozen and its
      // SSE socket dropped, the broker never replays the gap, and iOS can leave
      // EventSource in a zombie OPEN state without onerror. ApiContext recycles
      // a stream that cannot prove it survived, so that case arrives here too —
      // while a returning page whose stream did prove it fires nothing, having
      // already delivered the events.
      onConnected: () => {
        if (isFeedActive()) void reconcile();
        else void refreshUnread();
      },
      onError: (err) => {
        // ApiContext owns the explicit reconnect loop. Keep this a log, not a
        // crash, so the workbench stays usable during the HTTP fallback.
        console.debug('[inbox] sse error', err);
      },
    });
    return disconnect;
  }, [
    acceptSessionMutation,
    acceptUnreadMutation,
    api,
    applyUnreadMap,
    discardAuthorizedFeed,
    dismissHoldToast,
    isFeedActive,
    mergeRowCategories,
    oweWholeUnread,
    ownedPendingReads,
    readFeedForActiveConsumer,
    reconcile,
    reconcileSession,
    refreshUnread,
    syncProjectedUnread,
  ]);

  // Paint the last known first page and unread map while the live read is in
  // flight. Applied once, only before anything authoritative landed, and only
  // onto an empty feed and map, so it can never overwrite live data. The map is
  // painted without ``unreadLoaded``: the app-icon badge still waits for the
  // server (see ``badgeKnown``).
  //
  // The reader can change under a painted snapshot: a cold start replays the
  // last confirmed session (AuthGuard), and its check may confirm someone else.
  // The painted rows and counts are then another reader's, so they go the
  // moment a different reader is named, before any live read answers.
  useEffect(() => {
    let cancelled = false;
    let seededUnread = false;
    const dropSeed = () => {
      const seeded = seededIdsRef.current;
      seededPrincipalRef.current = null;
      if (seeded.size > 0) {
        seededIdsRef.current = new Set();
        const kept = inboxSessionsRef.current.filter((row) => !seeded.has(row.session_id));
        inboxSessionsRef.current = kept;
        setInboxSessions(kept);
      }
      if (cursorRef.current === OFFLINE_LOCAL_STORE_CURSOR || authoritativePrincipalRef.current === null) {
        applyNextCursor(null);
      }
      if (seededUnread && !wholeUnreadAppliedRef.current) {
        serverUnreadRef.current = {};
        serverFirstLettersRef.current = [];
        serverMarkedUnreadRef.current = new Set();
        markedUnreadRef.current = new Set();
        commitCategories({});
        setUnreadBySession({});
        setFirstLetters([]);
        setAppBadgeFirstLettersCount(0);
        setMarkedUnread(new Set());
        setAppBadgeUnreadBySession({});
        setAppBadgeMarkedUnread(new Set());
      }
      seededUnread = false;
    };
    const seed = async (principal: string | null) => {
      if (principal && seededPrincipalRef.current && principal !== seededPrincipalRef.current) dropSeed();
      if (!principal || feedCommittedRef.current) return;
      const epoch = offlineFallbackEpochRef.current;
      const snapshot = await readLocalSnapshot(INBOX_SNAPSHOT_KEY, INBOX_SNAPSHOT_SCHEMA, parseInboxSnapshot);
      if (cancelled || feedCommittedRef.current || offlineFallbackEpochRef.current !== epoch) return;
      if (getLocalSnapshotPrincipal() !== principal) return;
      if (snapshot) {
        if (inboxSessionsRef.current.length === 0 && snapshot.sessions.length > 0) {
          seededIdsRef.current = new Set(snapshot.sessions.map((row) => row.session_id));
          seededPrincipalRef.current = principal;
          inboxSessionsRef.current = snapshot.sessions;
          setInboxSessions(snapshot.sessions);
          mergeRowCategories(snapshot.sessions);
        }
        if (!wholeUnreadAppliedRef.current) {
          if (Object.keys(serverUnreadRef.current).length === 0 && serverFirstLettersRef.current.length === 0) {
            serverUnreadRef.current = snapshot.unread;
            serverFirstLettersRef.current = snapshot.firstLetters ?? [];
            if (snapshot.categories) {
              commitCategories({ ...serverCategoriesRef.current, ...snapshot.categories });
            }
            seededPrincipalRef.current = principal;
            seededUnread = true;
            setUnreadBySession(snapshot.unread);
            setFirstLetters(serverFirstLettersRef.current);
            setAppBadgeFirstLettersCount(serverFirstLettersRef.current.length);
            setAppBadgeUnreadBySession(snapshot.unread);
          }
        }
      }
      // If the initial live read already failed, or waits for its answer, before the reader was named,
      // fall back to `localStore` sessions now (and enable offline paging past
      // the snapshot's first page).
      if (
        !refusedByServerRef.current
        && ((feedStatusRef.current === 'failed' && !broadReadInFlightRef.current) || feedUnansweredRef.current)
        && !feedLoadedRef.current
      ) {
        const stored = await listLocalStoreSessions();
        if (
          cancelled
          || refusedByServerRef.current
          || stored.length === 0
          || feedCommittedRef.current
          || feedLoadedRef.current
          || offlineFallbackEpochRef.current !== epoch
          || getLocalSnapshotPrincipal() !== principal
        ) {
          return;
        }
        const candidates = stored
          .map((entry) => inboxSessionFromLocalStore(entry, unreadBySessionRef.current[entry.session.id] ?? 0))
          .filter((row): row is InboxSession => row !== null)
          .sort(byActivityDesc);
        if (candidates.length === 0) return;
        const existingIds = new Set(inboxSessionsRef.current.map((row) => row.session_id));
        if (existingIds.size === 0) {
          const firstPage = candidates.slice(0, PAGE_SIZE);
          for (const row of firstPage) {
            seededIdsRef.current.add(row.session_id);
            existingIds.add(row.session_id);
          }
          seededPrincipalRef.current = principal;
          inboxSessionsRef.current = firstPage;
          setInboxSessions(firstPage);
          mergeRowCategories(firstPage);
        }
        if (!serverCursorRef.current && candidates.some((row) => !existingIds.has(row.session_id))) {
          seededPrincipalRef.current ??= principal;
          applyNextCursor(OFFLINE_LOCAL_STORE_CURSOR);
        }
      }
    };
    void seed(getLocalSnapshotPrincipal());
    let lastPrincipal: string | null = getLocalSnapshotPrincipal();
    const unsubscribe = subscribeLocalSnapshotPrincipal((principal) => {
      // A live read committed for one reader does not make the feed another's:
      // when a different reader is named (a replayed session confirmed as someone
      // else, say), the snapshot has no owner until the next whole-window read
      // names one, so nothing on screen is stored under the wrong reader and the
      // new reader's snapshot resumes with its first live read.
      if (authoritativePrincipalRef.current !== null && authoritativePrincipalRef.current !== principal) {
        authoritativePrincipalRef.current = null;
      }
      if (principal !== lastPrincipal) {
        lastPrincipal = principal;
        refusedByServerRef.current = false;
        if (seededPrincipalRef.current && seededPrincipalRef.current !== principal) {
          dropSeed();
        }
      }
      offlineFallbackEpochRef.current += 1;
      void seed(principal);
    });
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [applyNextCursor, commitCategories, mergeRowCategories]);

  // Keep the snapshot current: write the first page and the whole unread map a
  // moment after they settle, and right away when the page is hidden (a mobile
  // web app is often frozen or reloaded from there). Only state the server has
  // answered for is written, and only for the reader it was read for.
  useEffect(() => {
    const write = () => {
      if (!feedCommittedRef.current || !unreadLoaded || wholeUnreadOwedRef.current || heldAllRef.current !== null) return;
      const principal = authoritativePrincipalRef.current;
      if (!principal || principal !== getLocalSnapshotPrincipal()) return;
      void writeLocalSnapshot(INBOX_SNAPSHOT_KEY, INBOX_SNAPSHOT_SCHEMA, {
        sessions: inboxSessions
          .filter((row) => !seededIdsRef.current.has(row.session_id))
          .slice(0, PAGE_SIZE),
        unread: unreadBySession,
        categories: categoryBySession,
        ...(firstLetters.length > 0 ? { firstLetters } : {}),
      } satisfies InboxSnapshot);
    };
    const timer = window.setTimeout(write, INBOX_SNAPSHOT_WRITE_DELAY_MS);
    const onHidden = () => {
      if (document.visibilityState === 'hidden') write();
    };
    document.addEventListener('visibilitychange', onHidden);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onHidden);
    };
  }, [categoryBySession, firstLetters, inboxSessions, unreadBySession, unreadLoaded]);

  const totalUnread = useMemo(
    () => Object.values(unreadBySession).reduce((sum, n) => sum + (n || 0), 0) + firstLetters.length,
    [firstLetters.length, unreadBySession],
  );
  const unreadSessions = useMemo(
    () => Object.values(unreadBySession).filter((n) => (n || 0) > 0).length + firstLetters.length,
    [firstLetters.length, unreadBySession],
  );
  // The badges outside the app count only categories whose notifications are on.
  // They wait for the switches and the Bot list as they wait for the map: before
  // all three are known, a badge the push worker set while the app was closed is
  // the better number.
  const { preferences, loaded: preferencesLoaded } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const unreadSplit = splitUnread(unreadBySession, roster.sessionIds, categoryBySession);
  const unreadByCategory = useMemo(
    () => ({ bot: unreadSplit.bot, session: unreadSplit.session }),
    [unreadSplit.bot, unreadSplit.session],
  );
  const badgeTotal = useMemo(
    () => loudUnread({ bot: unreadByCategory.bot, session: unreadByCategory.session + firstLetters.length }, preferences),
    [firstLetters.length, unreadByCategory, preferences],
  );
  // OS app-icon badge (PWA setAppBadge / native badge / Android notifications) keeps
  // the server's number until held "Mark all read" writes actually go.
  const appBadgeUnreadSplit = splitUnread(appBadgeUnreadBySession, roster.sessionIds, categoryBySession);
  const appBadgeTotal = useMemo(
    () => loudUnread({ bot: appBadgeUnreadSplit.bot, session: appBadgeUnreadSplit.session + appBadgeFirstLettersCount }, preferences),
    [appBadgeFirstLettersCount, appBadgeUnreadSplit.bot, appBadgeUnreadSplit.session, preferences],
  );
  const badgeKnown = unreadLoaded && preferencesLoaded && roster.known;

  // Mirror the badge total onto the installed PWA's home-screen icon badge so
  // the icon matches the in-app Inbox badge. The push service worker (push-sw.js)
  // sets this while the app is closed; this keeps it live while the app is open —
  // reading clears it, a new reply bumps it. Best-effort + feature-detected:
  // browsers without the Badging API (and non-installed tabs) simply no-op, and a
  // rejected badge promise is swallowed so it never surfaces as an app error.
  //
  // Gated on ``badgeKnown``: until the first authoritative unread map arrives,
  // ``appBadgeTotal`` is just the default 0, and clearing here would wipe a badge
  // the service worker set while the app was closed if that initial load is slow,
  // fails, or redirects on an expired session. Once loaded, a real 0 clears it.
  // A fresh authoritative map reasserts the badge even when its numeric sum
  // is unchanged: a worker may have written an older sum between reads.
  //
  // The native App (WKWebView, no Badging API) takes the same total through its
  // bridge, 0 included; a shell without the capability is left as it was.
  useEffect(() => {
    const nav = navigator as Navigator & {
      setAppBadge?: (contents?: number) => Promise<void>;
      clearAppBadge?: () => Promise<void>;
    };
    if (!badgeKnown || hasAndroidLocalNotifications()) return;
    if (setNativeBadge(appBadgeTotal)) return;
    if (!('setAppBadge' in nav)) return;
    const op = appBadgeTotal > 0 ? nav.setAppBadge?.(appBadgeTotal) : nav.clearAppBadge?.();
    void op?.catch?.(() => {});
    // Fence a background worker read that started before this authoritative
    // map arrived. The worker serializes its own setter after this message, so
    // a late Push response cannot be the final badge write.
    try {
      navigator.serviceWorker?.controller?.postMessage({
        type: 'vibe.app-badge-current',
        count: appBadgeTotal,
      });
    } catch {
      // The direct badge write above still works without a controlling worker.
    }
  }, [unreadReassertEpoch, appBadgeUnreadBySession, appBadgeTotal, badgeKnown]);

  useEffect(() => {
    if (!badgeKnown) return;
    return watchNativeCompatibilityReady(() => {
      if (!hasAndroidLocalNotifications()) return;
      syncAndroidLocalNotifications(Object.fromEntries(Object.entries(appBadgeUnreadBySession).filter(
        ([sessionId, count]) =>
          count > 0 &&
          !(appBadgeMarkedUnread.has(sessionId) && count <= 1) &&
          isCategoryLoud(preferences, inboxCategory(sessionId, roster.sessionIds, categoryBySession)),
      )));
    });
  }, [badgeKnown, preferences, roster.sessionIds, appBadgeUnreadBySession, appBadgeMarkedUnread, categoryBySession, unreadReassertEpoch]);

  // A worker can finish a background badge write after this page's last
  // unread update. Revalidate on its completion signal and whenever the page
  // returns from suspension, even if the local unread total did not change.
  useEffect(() => {
    if (!('serviceWorker' in navigator) || !('setAppBadge' in navigator)) return;
    const onWorkerMessage = (event: MessageEvent) => {
      if (event.data?.type === 'vibe.push-badge-refresh') void refreshUnread(true);
    };
    const unsubscribeResume = onPageReactivated(() => void refreshUnread());
    navigator.serviceWorker.addEventListener('message', onWorkerMessage);
    return () => {
      unsubscribeResume();
      navigator.serviceWorker.removeEventListener('message', onWorkerMessage);
    };
  }, [refreshUnread]);

  // In the native App a push sets the icon badge while the App is away (its
  // notification service extension stamps the instance's total). Coming back,
  // read the counts again: the fresh map reasserts the badge above, so the icon
  // never keeps a number from while the App was away.
  useEffect(() => {
    let unsubscribe: (() => void) | undefined;
    const stopWatching = watchNativeCompatibilityReady(() => {
      if (!unsubscribe && (hasNativeCapability('badge') || hasAndroidLocalNotifications())) {
        unsubscribe = onPageReactivated(() => void refreshUnread());
      }
    });
    return () => {
      stopWatching?.();
      unsubscribe?.();
    };
  }, [refreshUnread]);

  // Browser tabs have no Badging API. Keep their favicon useful while the
  // Inbox map is authoritative, and restore the original icon after reading.
  useEffect(() => {
    if (!badgeKnown) return;
    syncFaviconBadge(badgeTotal);
  }, [badgeTotal, badgeKnown]);

  const commitAll = useCallback(() => commitMarkAllRead(), [commitMarkAllRead]);

  const actionsValue = useMemo<WorkbenchInboxActions>(
    () => ({
      refresh,
      loadMore,
      markRead,
      markUnread,
      markAllRead,
      commitMarkAllRead: commitAll,
      activateFeed,
    }),
    [activateFeed, commitAll, loadMore, markAllRead, markRead, markUnread, refresh],
  );

  const value = useMemo<InboxState>(
    () => ({
      inboxSessions,
      firstLetters,
      unreadBySession,
      categoryBySession,
      markedUnread,
      unreadLoaded,
      totalUnread,
      unreadSessions,
      badgeTotal,
      nextCursor,
      feedStatus,
      archiveUnavailable,
      loading,
      loadingMore,
      ...actionsValue,
    }),
    [
      actionsValue,
      archiveUnavailable,
      categoryBySession,
      firstLetters,
      inboxSessions,
      unreadBySession,
      markedUnread,
      unreadLoaded,
      totalUnread,
      unreadSessions,
      badgeTotal,
      nextCursor,
      feedStatus,
      loading,
      loadingMore,
    ],
  );

  const [store] = useState(() =>
    createWorkbenchInboxTrackedStore({
      inboxSessions,
      firstLetters,
      unreadBySession,
      categoryBySession,
      markedUnread,
      unreadLoaded,
      totalUnread,
      unreadSessions,
      badgeTotal,
      nextCursor,
      feedStatus,
      archiveUnavailable,
      loading,
      loadingMore,
    }),
  );
  useLayoutEffect(() => {
    store.update(value);
  }, [store, value]);

  return (
    <WorkbenchInboxStoreContext.Provider value={store}>
      <WorkbenchInboxActionsContext.Provider value={actionsValue}>
        <WorkbenchInboxContext.Provider value={value}>{children}</WorkbenchInboxContext.Provider>
      </WorkbenchInboxActionsContext.Provider>
    </WorkbenchInboxStoreContext.Provider>
  );
};
