// Phase 2 local store sync engine (docs/plans/local-sync-store.md §5):
// pulls sealed-cursor session and message deltas, runs visibility & policy
// checks on `POST /api/sync/visible`, and coordinates D7/D8 unhide-after-verify.
//
// Invariants:
//  * Cursors (`sync_cursor`, `next_cursor`, `resume_cursor`, `snapshot_after`)
//    are completely opaque: never parsed, compared, or constructed client-side.
//  * Empty `changes` pages with `has_more: true` always continue paging.
//  * Every sync response is strictly reader-fenced inside `localStore`.
//  * All three endpoints never renew a remote sign-in; `POST /api/sync/visible`
//    is CSRF-protected via `apiFetch`.
//  * Against an older instance (HTTP 404 on `/api/sync/*`), degrades silently
//    to Phase 1 / Step 1 mode for the document without surfacing errors.

import { apiFetch } from '../apiFetch';
import { whenIdle } from '../chatPrefetch';
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from '../localSnapshots';
import {
  applyLocalStoreRoomChanges,
  applyLocalStoreSyncSessions,
  applyLocalStoreVisibility,
  beginLocalStoreRead,
  forgetLocalStoreSession,
  hideLocalStoreForExpiry,
  readLocalStoreSyncState,
  wipeLocalStore,
  type SyncRoomChangesPayload,
  type SyncSessionsPayload,
  type SyncVisiblePayload,
} from './index';
import { isLocalStoreHidden, registerLocalStoreAuthCheckHook } from './syncBridge';

/** Safe wrapper for callers whose test suites partially mock `lib/localStore`. */
export function hideLocalStoreForExpiryIfAvailable(fallbackWipe: () => Promise<void>): Promise<void> {
  try {
    if (typeof hideLocalStoreForExpiry === 'function') return hideLocalStoreForExpiry();
  } catch {
    // Partial test mock without `hideLocalStoreForExpiry`: fall back to `wipeLocalStore`.
  }
  return fallbackWipe();
}

const SYNC_PAGE_LIMIT = 200;
const VISIBLE_BATCH_LIMIT = 500;
const MAX_SYNC_PAGES_PER_PASS = 100;
const MAX_RESETS_PER_PASS = 1;
const PERIODIC_SYNC_MS = 10 * 60 * 1000;

type SyncCapability = 'unknown' | 'supported' | 'unsupported';

let syncCapability: SyncCapability = 'unknown';
let activeReader: string | null = getLocalSnapshotPrincipal();
let visibilityInFlight: Promise<boolean> | null = null;
let sessionsInFlight: Promise<boolean> | null = null;
const roomInFlight = new Map<string, Promise<RoomSyncOutcome>>();

function resetEngineForReader(nextReader: string | null): void {
  activeReader = nextReader;
  syncCapability = 'unknown';
  visibilityInFlight = null;
  sessionsInFlight = null;
  roomInFlight.clear();
}

function syncReaderFence(): string | null {
  const current = getLocalSnapshotPrincipal();
  if (current !== activeReader) resetEngineForReader(current);
  return current;
}

/** Whether the connected instance has confirmed Phase 2 sync support and the
 *  store is currently visible (not hidden pending visibility verification). */
export function isLocalStoreSyncActive(): boolean {
  const reader = syncReaderFence();
  return Boolean(reader && syncCapability === 'supported' && !isLocalStoreHidden(reader));
}

const isOnline = () => typeof navigator === 'undefined' || navigator.onLine !== false;
const isVisible = () => typeof document === 'undefined' || document.visibilityState === 'visible';

type FetchSyncResult<T> =
  | { kind: 'ok'; data: T }
  | { kind: 'unsupported' }
  | { kind: 'auth_refused'; status: number }
  | { kind: 'not_found' }
  | { kind: 'error' };

async function fetchSyncJson<T>(
  path: string,
  init: RequestInit = {},
  { notFoundMeansUnsupported = false }: { notFoundMeansUnsupported?: boolean } = {},
): Promise<FetchSyncResult<T>> {
  try {
    const response = await apiFetch(path, {
      ...init,
      headers: {
        ...(init.headers ?? {}),
        'X-Avibe-Prefetch': '1',
      },
    });
    if (response.status === 404) {
      return notFoundMeansUnsupported ? { kind: 'unsupported' } : { kind: 'not_found' };
    }
    if (response.status === 401 || response.status === 403) {
      return { kind: 'auth_refused', status: response.status };
    }
    if (!response.ok) return { kind: 'error' };
    const data = (await response.json()) as T;
    if (!data || typeof data !== 'object') return { kind: 'error' };
    return { kind: 'ok', data };
  } catch {
    return { kind: 'error' };
  }
}

/** Check every held session ID against `POST /api/sync/visible` in batches of
 *  at most 500, removing unreadable rooms, purging rooms whose role or
 *  `details_hidden` changed, wiping on `instance_role` change, and unhiding
 *  the store (D7/D8) only once every batch succeeds. */
export function runLocalStoreVisibilityCheck(
  options: { sessionIds?: readonly string[]; triggerSessionSyncOnDigestChange?: boolean } = {},
): Promise<boolean> {
  const readerAtStart = syncReaderFence();
  if (!readerAtStart || !isOnline() || syncCapability === 'unsupported') return Promise.resolve(false);
  if (visibilityInFlight && !options.sessionIds) return visibilityInFlight;

  const run = async (): Promise<boolean> => {
    if (typeof readLocalStoreSyncState !== 'function') return false;
    const state = await readLocalStoreSyncState();
    if (!state || state.reader !== readerAtStart || getLocalSnapshotPrincipal() !== readerAtStart) return false;

    const targetIds = options.sessionIds
      ? [...new Set(options.sessionIds)]
      : state.heldSessionIds;

    // Even when `targetIds` is empty, run one check if the store is hidden
    // pending verification or we haven't established instanceRole/syncCapability yet.
    const batches: string[][] = [];
    if (targetIds.length === 0) {
      if (!state.hiddenUntilVerified && syncCapability === 'supported') return true;
      batches.push([]);
    } else {
      for (let i = 0; i < targetIds.length; i += VISIBLE_BATCH_LIMIT) {
        batches.push(targetIds.slice(i, i + VISIBLE_BATCH_LIMIT));
      }
    }

    let digestChanged = false;
    let wiped = false;
    for (let i = 0; i < batches.length; i += 1) {
      if (getLocalSnapshotPrincipal() !== readerAtStart) return false;
      const batch = batches[i]!;
      const isFinalBatch = i === batches.length - 1;
      const ticket = beginLocalStoreRead('__sync_visible__');
      const result = await fetchSyncJson<SyncVisiblePayload>(
        '/api/sync/visible',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_ids: batch }),
        },
        { notFoundMeansUnsupported: true },
      );
      if (getLocalSnapshotPrincipal() !== readerAtStart) return false;
      if (result.kind === 'unsupported') {
        syncCapability = 'unsupported';
        if (state.hiddenUntilVerified) await wipeLocalStore();
        return false;
      }
      if (result.kind === 'auth_refused') {
        if (state.hiddenUntilVerified) await wipeLocalStore();
        return false;
      }
      if (result.kind !== 'ok') {
        // Transient error: keep store hidden if it was hidden; retry on next trigger.
        return false;
      }
      syncCapability = 'supported';
      const applied = await applyLocalStoreVisibility(ticket, batch, result.data, {
        finalize: isFinalBatch && !options.sessionIds,
      });
      if (!applied) return false;
      if (applied.accessDigestChanged) digestChanged = true;
      if (applied.wiped) {
        wiped = true;
        break;
      }
    }

    if ((digestChanged || wiped) && options.triggerSessionSyncOnDigestChange !== false) {
      void syncLocalStoreSessions();
    }
    return true;
  };

  const promise = run().finally(() => {
    if (visibilityInFlight === promise) visibilityInFlight = null;
  });
  if (!options.sessionIds) visibilityInFlight = promise;
  return promise;
}

/** Pull session list changes (snapshot handoff + incremental pages) from
 *  `GET /api/sync/sessions`, continuing across empty `has_more` pages. */
export function syncLocalStoreSessions(): Promise<boolean> {
  const readerAtStart = syncReaderFence();
  if (!readerAtStart || !isOnline() || syncCapability === 'unsupported') return Promise.resolve(false);
  if (sessionsInFlight) return sessionsInFlight;

  const run = async (): Promise<boolean> => {
    if (typeof readLocalStoreSyncState !== 'function') return false;
    let resets = 0;
    let pages = 0;
    let sawDigestChange = false;
    while (pages < MAX_SYNC_PAGES_PER_PASS) {
      if (getLocalSnapshotPrincipal() !== readerAtStart || !isOnline()) return false;
      const state = await readLocalStoreSyncState();
      if (!state || state.reader !== readerAtStart) return false;
      // Do not advance sessions while hidden pending visibility check.
      if (state.hiddenUntilVerified) return false;

      const params = new URLSearchParams({ limit: String(SYNC_PAGE_LIMIT) });
      if (state.snapshotAfter) {
        params.set('snapshot_after', state.snapshotAfter);
      } else if (state.sessionsCursor) {
        params.set('cursor', state.sessionsCursor);
      }
      const ticket = beginLocalStoreRead('__sync_sessions__');
      const result = await fetchSyncJson<SyncSessionsPayload>(
        `/api/sync/sessions?${params.toString()}`,
        { method: 'GET' },
        { notFoundMeansUnsupported: true },
      );
      if (getLocalSnapshotPrincipal() !== readerAtStart) return false;
      if (result.kind === 'unsupported') {
        syncCapability = 'unsupported';
        return false;
      }
      if (result.kind !== 'ok') return false;

      syncCapability = 'supported';
      const applied = await applyLocalStoreSyncSessions(ticket, result.data);
      if (!applied) return false;
      pages += 1;
      if (applied.accessDigestChanged) sawDigestChange = true;
      if (applied.wiped) {
        if (resets >= MAX_RESETS_PER_PASS) return true;
        resets += 1;
        continue;
      }
      if (applied.reset) {
        if (resets >= MAX_RESETS_PER_PASS) return true;
        resets += 1;
        continue;
      }
      // Continue paging whenever `has_more` is true (even on empty `changes` pages),
      // and when a snapshot just finished (`!has_more` with `snapshot_after`/`resume_cursor`)
      // run one incremental pass immediately to catch changes made during the snapshot.
      const finishedSnapshot = !result.data.has_more
        && ('snapshot_after' in result.data || 'resume_cursor' in result.data);
      if (result.data.has_more || finishedSnapshot) {
        continue;
      }
      break;
    }
    if (sawDigestChange) {
      void runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    }
    return true;
  };

  const promise = run().finally(() => {
    if (sessionsInFlight === promise) sessionsInFlight = null;
  });
  sessionsInFlight = promise;
  return promise;
}

export type RoomSyncOutcome =
  | { kind: 'synced'; changedIds: string[] }
  | { kind: 'reset' }
  | { kind: 'no_cursor' }
  | { kind: 'forbidden_or_gone' }
  | { kind: 'unavailable' };

/** Pull incremental message changes for one room (`GET /api/sessions/:id/changes`)
 *  from its stored opaque `syncCursor`, continuing across empty `has_more` pages. */
export function syncLocalStoreRoom(sessionId: string): Promise<RoomSyncOutcome> {
  const readerAtStart = syncReaderFence();
  if (!sessionId || !readerAtStart || !isOnline() || syncCapability === 'unsupported') {
    return Promise.resolve({ kind: 'unavailable' });
  }
  const existing = roomInFlight.get(sessionId);
  if (existing) return existing;

  const run = async (): Promise<RoomSyncOutcome> => {
    if (typeof readLocalStoreSyncState !== 'function') return { kind: 'unavailable' };
    const allChanged: string[] = [];
    let pages = 0;
    let sawDigestChange = false;
    while (pages < MAX_SYNC_PAGES_PER_PASS) {
      if (getLocalSnapshotPrincipal() !== readerAtStart || !isOnline()) {
        return { kind: 'unavailable' };
      }
      const state = await readLocalStoreSyncState();
      if (!state || state.reader !== readerAtStart || state.hiddenUntilVerified) {
        return { kind: 'unavailable' };
      }
      const cursor = state.sessionCursors[sessionId];
      if (!cursor) {
        return pages > 0 ? { kind: 'synced', changedIds: allChanged } : { kind: 'no_cursor' };
      }

      const params = new URLSearchParams({ since: cursor, limit: String(SYNC_PAGE_LIMIT) });
      const ticket = beginLocalStoreRead(sessionId);
      const result = await fetchSyncJson<SyncRoomChangesPayload>(
        `/api/sessions/${encodeURIComponent(sessionId)}/changes?${params.toString()}`,
        { method: 'GET' },
        { notFoundMeansUnsupported: false },
      );
      if (getLocalSnapshotPrincipal() !== readerAtStart) return { kind: 'unavailable' };
      if (result.kind === 'not_found') {
        // 404 on `/changes` for a server that has not confirmed sync could mean an older
        // server; only forget the session when Phase 2 sync is known to be supported.
        if (syncCapability === 'supported') {
          await forgetLocalStoreSession(sessionId);
          return { kind: 'forbidden_or_gone' };
        }
        return { kind: 'unavailable' };
      }
      if (result.kind === 'auth_refused') {
        if (result.status === 403 && syncCapability === 'supported') {
          await forgetLocalStoreSession(sessionId);
        }
        return { kind: 'forbidden_or_gone' };
      }
      if (result.kind !== 'ok') return { kind: 'unavailable' };

      syncCapability = 'supported';
      const applied = await applyLocalStoreRoomChanges(ticket, sessionId, result.data);
      if (!applied) return { kind: 'unavailable' };
      pages += 1;
      if (applied.accessDigestChanged) sawDigestChange = true;
      if (applied.wiped || applied.reset) {
        if (sawDigestChange) void runLocalStoreVisibilityCheck();
        return { kind: 'reset' };
      }
      allChanged.push(...applied.changedIds);
      if (!result.data.has_more) break;
    }
    if (sawDigestChange) void runLocalStoreVisibilityCheck();
    return { kind: 'synced', changedIds: allChanged };
  };

  const promise = run().finally(() => {
    if (roomInFlight.get(sessionId) === promise) roomInFlight.delete(sessionId);
  });
  roomInFlight.set(sessionId, promise);
  return promise;
}

/** Run a full foreground catch-up cycle (visibility check, then session sync). */
export async function syncLocalStoreNow(): Promise<void> {
  const ok = await runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
  if (ok) await syncLocalStoreSessions();
}

// ---------------------------------------------------------------------------
// Lifecycle driver (mounted once by WorkbenchEventsController)

let mountCount = 0;
let stopDriver: (() => void) | null = null;

export function startLocalStoreSync(): () => void {
  mountCount += 1;
  if (mountCount === 1) {
    const unregisterAuthHook = registerLocalStoreAuthCheckHook(async () => {
      const ok = await runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
      if (!ok) {
        await wipeLocalStore();
        return;
      }
      await syncLocalStoreSessions();
    });

    let cancelIdle: (() => void) | null = null;
    const scheduleSync = ({ immediate = false }: { immediate?: boolean } = {}) => {
      if (!isVisible() || !isOnline()) return;
      const reader = getLocalSnapshotPrincipal();
      if (!reader) return;
      if (immediate || isLocalStoreHidden(reader)) {
        if (cancelIdle) {
          cancelIdle();
          cancelIdle = null;
        }
        void syncLocalStoreNow();
        return;
      }
      if (cancelIdle) return;
      cancelIdle = whenIdle(() => {
        cancelIdle = null;
        if (isVisible() && isOnline()) void syncLocalStoreNow();
      });
    };

    const onVisibleOrOnline = () => {
      scheduleSync({ immediate: syncCapability === 'supported' });
    };
    const unsubscribePrincipal = subscribeLocalSnapshotPrincipal((nextReader) => {
      resetEngineForReader(nextReader);
      if (nextReader) scheduleSync({ immediate: isLocalStoreHidden(nextReader) });
    });
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibleOrOnline);
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('online', onVisibleOrOnline);
    }
    const timer = typeof setInterval === 'function'
      ? setInterval(() => {
        if (isVisible() && isOnline() && syncCapability === 'supported') void syncLocalStoreNow();
      }, PERIODIC_SYNC_MS)
      : null;

    if (getLocalSnapshotPrincipal()) {
      scheduleSync({ immediate: isLocalStoreHidden() });
    }

    stopDriver = () => {
      if (cancelIdle) {
        cancelIdle();
        cancelIdle = null;
      }
      unregisterAuthHook();
      unsubscribePrincipal();
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibleOrOnline);
      }
      if (typeof window !== 'undefined') {
        window.removeEventListener('online', onVisibleOrOnline);
      }
      if (timer !== null) clearInterval(timer);
      stopDriver = null;
    };
  }

  let released = false;
  return () => {
    if (released) return;
    released = true;
    mountCount = Math.max(0, mountCount - 1);
    if (mountCount === 0) stopDriver?.();
  };
}
