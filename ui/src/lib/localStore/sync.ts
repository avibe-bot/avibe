// Phase 2 local store sync engine (docs/plans/local-sync-store.md §5):
// pulls sealed-cursor session and message deltas, runs visibility & policy
// checks on `POST /api/sync/visible`, and coordinates D7/D8 unhide-after-verify.
//
// Invariants:
//  * Cursors (`sync_cursor`, `next_cursor`, `resume_cursor`, `snapshot_after`)
//    are completely opaque: never parsed, compared, or constructed client-side.
//  * Empty `changes` pages with `has_more: true` always continue paging.
//  * Every sync response is strictly reader-fenced and epoch-fenced inside `localStore`.
//  * All sync reads serialize through one per-tab queue and cross-tab Web Lock
//    so concurrent tabs/events do not collide into server 429s; `Retry-After`
//    and transient errors stay hidden and retry without wiping.
//  * All three endpoints never renew a remote sign-in; `POST /api/sync/visible`
//    is CSRF-protected via `apiFetch`.
//  * Against an older instance (HTTP 404 on `/api/sync/*`), degrades silently
//    to Phase 1 / Step 1 mode for the document without surfacing errors.

import * as apiFetchModule from '../apiFetch';
import { whenIdle } from '../chatPrefetch';
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from '../localSnapshots';
import {
  applyLocalStoreRoomChanges,
  applyLocalStoreSyncSessions,
  applyLocalStoreVisibility,
  beginLocalStoreRead,
  forgetLocalStoreSession,
  hideLocalStoreForAuthCheck,
  hideLocalStoreForExpiry,
  markLocalStoreSyncUnsupported,
  readLocalStoreRoomSyncState,
  readLocalStoreSyncState,
  wipeLocalStoreForCurrentReader,
  type SyncRoomChangesPayload,
  type SyncSessionsPayload,
  type SyncVisiblePayload,
} from './index';
import type { OrderKey } from './ranges';
import {
  isLocalStoreHidden,
  isLocalStoreSyncEnabledMirrored,
  registerLocalStoreAuthCheckHook,
} from './syncBridge';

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
const MAX_VISIBILITY_PASSES = 3;
const SYNC_REQUEST_DEADLINE_MS = 15_000;
const PERIODIC_SYNC_MS = 10 * 60 * 1000;
const INITIAL_RETRY_BACKOFF_MS = 2_000;
const MAX_RETRY_BACKOFF_MS = 60_000;
const SYNC_LOCK_NAME = 'avibe.local-store.sync';

type SyncCapability = 'unknown' | 'supported' | 'unsupported';

let syncCapability: SyncCapability = 'unknown';
let activeReader: string | null = getLocalSnapshotPrincipal();
let visibilityGeneration = 0;
let syncChain: Promise<unknown> = Promise.resolve();
let retryTimer: ReturnType<typeof setTimeout> | null = null;
let consecutiveTransientFailures = 0;
let activeVisibilityCheck: { generation: number; promise: Promise<boolean> } | null = null;
let sessionsInFlight: Promise<boolean> | null = null;
const roomInFlight = new Map<string, Promise<RoomSyncOutcome>>();

function clearRetryTimer(): void {
  if (retryTimer !== null) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
}

function resetEngineForReader(nextReader: string | null): void {
  activeReader = nextReader;
  syncCapability = 'unknown';
  visibilityGeneration += 1;
  consecutiveTransientFailures = 0;
  clearRetryTimer();
  activeVisibilityCheck = null;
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

function parseRetryAfterMs(header: string | null): number | null {
  if (!header) return null;
  const trimmed = header.trim();
  if (!trimmed) return null;
  const seconds = Number(trimmed);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.min(Math.max(100, Math.round(seconds * 1000)), MAX_RETRY_BACKOFF_MS);
  }
  const dateMs = Date.parse(trimmed);
  if (Number.isFinite(dateMs)) {
    return Math.min(Math.max(100, dateMs - Date.now()), MAX_RETRY_BACKOFF_MS);
  }
  return null;
}

function scheduleHiddenRetry(reader: string, retryAfterMs: number | null): void {
  if (getLocalSnapshotPrincipal() !== reader || !isOnline()) return;
  consecutiveTransientFailures += 1;
  const backoff = retryAfterMs ?? Math.min(
    INITIAL_RETRY_BACKOFF_MS * (2 ** (consecutiveTransientFailures - 1)),
    MAX_RETRY_BACKOFF_MS,
  );
  clearRetryTimer();
  retryTimer = setTimeout(() => {
    retryTimer = null;
    if (getLocalSnapshotPrincipal() !== reader || !isOnline()) return;
    if (isLocalStoreHidden(reader)) {
      void syncLocalStoreNow();
    }
  }, backoff);
}

/** Serialize sync network operations in this tab and coordinate across tabs
 *  via Web Locks so concurrent tabs do not collide into server 429s. */
function enqueueSync<T>(work: () => Promise<T>): Promise<T> {
  const run = async (): Promise<T> => {
    const locks = (globalThis.navigator as (Navigator & {
      locks?: {
        request?: <R>(name: string, callback: () => Promise<R>) => Promise<R>;
      };
    }) | undefined)?.locks;
    if (locks && typeof locks.request === 'function') {
      try {
        return await locks.request(SYNC_LOCK_NAME, work);
      } catch {
        return work();
      }
    }
    return work();
  };
  const next = syncChain.then(run, run);
  syncChain = next.catch(() => undefined);
  return next;
}

type FetchSyncResult<T> =
  | { kind: 'ok'; data: T }
  | { kind: 'unsupported' }
  | { kind: 'unauthorized' }
  | { kind: 'forbidden' }
  | { kind: 'not_found' }
  | { kind: 'transient'; retryAfterMs: number | null };

function raceWithAbort<T>(signal: AbortSignal, run: () => Promise<T>): Promise<T> {
  if (signal.aborted) {
    return Promise.reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
    run().then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
}

function runWithSyncDeadline<T>(
  deadlineMs: number,
  callerSignal: AbortSignal | undefined,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  let deadlineFn: typeof apiFetchModule.withApiDeadline | null = null;
  try {
    if (typeof apiFetchModule.withApiDeadline === 'function') {
      deadlineFn = apiFetchModule.withApiDeadline;
    }
  } catch {
    deadlineFn = null;
  }
  if (deadlineFn) {
    return deadlineFn(deadlineMs, callerSignal, (signal) => raceWithAbort(signal, () => run(signal)));
  }
  const controller = new AbortController();
  const onCallerAbort = () => controller.abort(callerSignal?.reason);
  if (callerSignal) {
    if (callerSignal.aborted) controller.abort(callerSignal.reason);
    else callerSignal.addEventListener('abort', onCallerAbort, { once: true });
  }
  const timer = setTimeout(() => {
    controller.abort(new DOMException('request timed out', 'AbortError'));
  }, deadlineMs);
  return raceWithAbort(controller.signal, () => run(controller.signal)).finally(() => {
    clearTimeout(timer);
    if (callerSignal) callerSignal.removeEventListener('abort', onCallerAbort);
  });
}

async function fetchSyncJson<T>(
  path: string,
  init: RequestInit = {},
  { notFoundMeansUnsupported = false }: { notFoundMeansUnsupported?: boolean } = {},
): Promise<FetchSyncResult<T>> {
  try {
    const response = await runWithSyncDeadline(
      SYNC_REQUEST_DEADLINE_MS,
      init.signal ?? undefined,
      (signal) => apiFetchModule.apiFetch(path, {
        ...init,
        signal,
        headers: {
          ...(init.headers ?? {}),
          'X-Avibe-Prefetch': '1',
        },
      }),
    );
    if (response.status === 404) {
      return notFoundMeansUnsupported ? { kind: 'unsupported' } : { kind: 'not_found' };
    }
    if (response.status === 401) {
      return { kind: 'unauthorized' };
    }
    if (response.status === 403) {
      return { kind: 'forbidden' };
    }
    if (response.status === 429 || response.status >= 500) {
      const retryAfterMs = parseRetryAfterMs(response.headers?.get?.('Retry-After') ?? null);
      return { kind: 'transient', retryAfterMs };
    }
    if (!response.ok) return { kind: 'transient', retryAfterMs: null };
    const data = (await response.json()) as T;
    if (!data || typeof data !== 'object') return { kind: 'transient', retryAfterMs: null };
    return { kind: 'ok', data };
  } catch {
    return { kind: 'transient', retryAfterMs: null };
  }
}

/** Check every held session ID against `POST /api/sync/visible` in batches of
 *  at most 500, removing unreadable rooms, purging rooms whose role or
 *  `details_hidden` changed, wiping on `instance_role` change or 403, and
 *  unhiding the store (D7/D8) only once every batch succeeds cleanly. */
export function runLocalStoreVisibilityCheck(
  options: {
    sessionIds?: readonly string[];
    triggerSessionSyncOnDigestChange?: boolean;
    /** Force a fresh check that never joins a check started before an auth change. */
    forceFresh?: boolean;
  } = {},
): Promise<boolean> {
  const readerAtStart = syncReaderFence();
  if (!readerAtStart || !isOnline() || syncCapability === 'unsupported') return Promise.resolve(false);
  if (options.forceFresh) visibilityGeneration += 1;
  const gen = visibilityGeneration;
  if (!options.sessionIds && !options.forceFresh && activeVisibilityCheck && activeVisibilityCheck.generation === gen) {
    return activeVisibilityCheck.promise;
  }

  const promise = enqueueSync(async (): Promise<boolean> => {
    if (typeof readLocalStoreSyncState !== 'function') return false;
    if (getLocalSnapshotPrincipal() !== readerAtStart || syncCapability === 'unsupported') return false;
    // A newer auth-change check superseded this queued check before it even started.
    if (!options.sessionIds && gen !== visibilityGeneration) return false;

    let digestChanged = false;
    let wiped = false;
    let completed = false;
    // Loop inside the same queue slot when a concurrent page write causes a
    // skipped forget, so we never deadlock waiting behind our own slot/Web Lock.
    for (let pass = 0; pass < MAX_VISIBILITY_PASSES; pass += 1) {
      if (getLocalSnapshotPrincipal() !== readerAtStart) return false;
      if (!options.sessionIds && gen !== visibilityGeneration) return false;

      const state = await readLocalStoreSyncState();
      if (!state || state.reader !== readerAtStart || getLocalSnapshotPrincipal() !== readerAtStart) return false;

      const targetIds = options.sessionIds
        ? [...new Set(options.sessionIds)]
        : state.heldSessionIds;

      const batches: string[][] = [];
      if (targetIds.length === 0) {
        if (!state.hiddenUntilVerified && syncCapability === 'supported') {
          completed = true;
          break;
        }
        batches.push([]);
      } else {
        for (let i = 0; i < targetIds.length; i += VISIBLE_BATCH_LIMIT) {
          batches.push(targetIds.slice(i, i + VISIBLE_BATCH_LIMIT));
        }
      }

      let skippedForget = false;
      for (let i = 0; i < batches.length; i += 1) {
        if (getLocalSnapshotPrincipal() !== readerAtStart) return false;
        if (!options.sessionIds && gen !== visibilityGeneration) return false;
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
        if (!options.sessionIds && gen !== visibilityGeneration) return false;
        if (result.kind === 'unsupported') {
          syncCapability = 'unsupported';
          clearRetryTimer();
          await markLocalStoreSyncUnsupported();
          if (state.hiddenUntilVerified || isLocalStoreHidden(readerAtStart)) {
            await wipeLocalStoreForCurrentReader();
          }
          return false;
        }
        if (result.kind === 'forbidden') {
          // 403 on `/api/sync/visible` means no instance read access at all: wipe
          // whether visible or hidden (while keeping reader claim if still named).
          clearRetryTimer();
          await wipeLocalStoreForCurrentReader();
          return false;
        }
        if (result.kind === 'unauthorized') {
          clearRetryTimer();
          await hideLocalStoreForExpiry();
          return false;
        }
        if (result.kind === 'transient') {
          // Stay hidden (if hidden) and retry with Retry-After / exponential backoff;
          // never wipe user history on a 429 or transient 5xx.
          if (state.hiddenUntilVerified || isLocalStoreHidden(readerAtStart)) {
            scheduleHiddenRetry(readerAtStart, result.retryAfterMs);
          }
          return false;
        }
        if (result.kind !== 'ok') return false;

        syncCapability = 'supported';
        consecutiveTransientFailures = 0;
        clearRetryTimer();
        const applied = await applyLocalStoreVisibility(ticket, batch, result.data, {
          finalize: isFinalBatch && !options.sessionIds,
        });
        if (!applied) return false;
        if (applied.skippedForget) skippedForget = true;
        if (applied.accessDigestChanged) digestChanged = true;
        if (applied.wiped) {
          wiped = true;
          break;
        }
      }

      if (wiped || !skippedForget || options.sessionIds) {
        completed = true;
        break;
      }
    }

    if (!completed) {
      if (isLocalStoreHidden(readerAtStart)) scheduleHiddenRetry(readerAtStart, null);
      return false;
    }

    if ((digestChanged || wiped) && options.triggerSessionSyncOnDigestChange !== false) {
      void syncLocalStoreSessions();
    }
    return true;
  }).finally(() => {
    if (activeVisibilityCheck?.promise === promise) activeVisibilityCheck = null;
  });

  if (!options.sessionIds) activeVisibilityCheck = { generation: gen, promise };
  return promise;
}

/** Pull session list changes (snapshot handoff + incremental pages) from
 *  `GET /api/sync/sessions`, continuing across empty `has_more` pages. */
export function syncLocalStoreSessions(): Promise<boolean> {
  const readerAtStart = syncReaderFence();
  if (!readerAtStart || !isOnline() || syncCapability === 'unsupported') return Promise.resolve(false);
  if (sessionsInFlight) return sessionsInFlight;

  const promise = enqueueSync(async (): Promise<boolean> => {
    if (typeof readLocalStoreSyncState !== 'function') return false;
    let resets = 0;
    let pages = 0;
    let sawDigestChange = false;
    while (pages < MAX_SYNC_PAGES_PER_PASS) {
      if (getLocalSnapshotPrincipal() !== readerAtStart || !isOnline() || syncCapability === 'unsupported') {
        return false;
      }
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
        await markLocalStoreSyncUnsupported();
        return false;
      }
      if (result.kind === 'forbidden') {
        await wipeLocalStoreForCurrentReader();
        return false;
      }
      if (result.kind === 'unauthorized') {
        await hideLocalStoreForExpiry();
        return false;
      }
      if (result.kind !== 'ok') return false;

      syncCapability = 'supported';
      consecutiveTransientFailures = 0;
      const applied = await applyLocalStoreSyncSessions(ticket, result.data);
      if (!applied) return false;
      pages += 1;
      if (applied.accessDigestChanged) sawDigestChange = true;
      if (applied.wiped || applied.reset) {
        if (resets >= MAX_RESETS_PER_PASS) return true;
        resets += 1;
        continue;
      }
      const finishedSnapshot = !result.data.has_more
        && ('snapshot_after' in result.data || 'resume_cursor' in result.data);
      if (result.data.has_more || finishedSnapshot) {
        continue;
      }
      break;
    }
    if (sawDigestChange) {
      await hideLocalStoreForAuthCheck(readerAtStart);
      void runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    }
    return true;
  }).finally(() => {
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

  const promise = enqueueSync(async (): Promise<RoomSyncOutcome> => {
    if (typeof readLocalStoreRoomSyncState !== 'function') return { kind: 'unavailable' };
    const allChanged: string[] = [];
    let pages = 0;
    let sawDigestChange = false;
    let carryMaxPulledKey: OrderKey | null = null;
    while (pages < MAX_SYNC_PAGES_PER_PASS) {
      if (getLocalSnapshotPrincipal() !== readerAtStart || !isOnline() || syncCapability === 'unsupported') {
        return { kind: 'unavailable' };
      }
      const state = await readLocalStoreRoomSyncState(sessionId);
      if (!state || state.reader !== readerAtStart || state.hiddenUntilVerified) {
        return { kind: 'unavailable' };
      }
      const cursor = state.syncCursor;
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
        if (syncCapability === 'supported') {
          await forgetLocalStoreSession(sessionId);
          return { kind: 'forbidden_or_gone' };
        }
        return { kind: 'unavailable' };
      }
      if (result.kind === 'forbidden') {
        if (syncCapability === 'supported') {
          await forgetLocalStoreSession(sessionId);
        }
        return { kind: 'forbidden_or_gone' };
      }
      if (result.kind === 'unauthorized') {
        await hideLocalStoreForExpiry();
        return { kind: 'forbidden_or_gone' };
      }
      if (result.kind !== 'ok') return { kind: 'unavailable' };

      syncCapability = 'supported';
      consecutiveTransientFailures = 0;
      const applied = await applyLocalStoreRoomChanges(ticket, sessionId, result.data, { carryMaxPulledKey });
      if (!applied) return { kind: 'unavailable' };
      pages += 1;
      carryMaxPulledKey = applied.maxPulledKey;
      if (applied.accessDigestChanged) sawDigestChange = true;
      if (applied.wiped || applied.reset) {
        if (sawDigestChange) {
          await hideLocalStoreForAuthCheck(readerAtStart);
          void runLocalStoreVisibilityCheck({ forceFresh: true });
        }
        return { kind: 'reset' };
      }
      allChanged.push(...applied.changedIds);
      if (!result.data.has_more) break;
    }
    if (sawDigestChange) {
      await hideLocalStoreForAuthCheck(readerAtStart);
      void runLocalStoreVisibilityCheck({ forceFresh: true });
    }
    return { kind: 'synced', changedIds: allChanged };
  }).finally(() => {
    if (roomInFlight.get(sessionId) === promise) roomInFlight.delete(sessionId);
  });

  roomInFlight.set(sessionId, promise);
  return promise;
}

/** Run a full foreground catch-up cycle (visibility check, then session sync). */
export async function syncLocalStoreNow({ forceFresh = false }: { forceFresh?: boolean } = {}): Promise<void> {
  const ok = await runLocalStoreVisibilityCheck({
    forceFresh,
    triggerSessionSyncOnDigestChange: false,
  });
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
      // Never join an in-flight check started before the authorization change,
      // and never wipe on transient 429/5xx: stay hidden and retry automatically.
      const ok = await runLocalStoreVisibilityCheck({
        forceFresh: true,
        triggerSessionSyncOnDigestChange: false,
      });
      if (ok) await syncLocalStoreSessions();
    });

    let cancelIdle: (() => void) | null = null;
    const scheduleSync = ({ immediate = false }: { immediate?: boolean } = {}) => {
      if (!isVisible() || !isOnline()) return;
      const reader = getLocalSnapshotPrincipal();
      if (!reader) return;
      const urgent = immediate || isLocalStoreHidden(reader) || isLocalStoreSyncEnabledMirrored(reader);
      if (urgent) {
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
      scheduleSync({ immediate: syncCapability === 'supported' || isLocalStoreHidden() });
    };
    const unsubscribePrincipal = subscribeLocalSnapshotPrincipal((nextReader) => {
      resetEngineForReader(nextReader);
      if (nextReader) scheduleSync();
    });
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibleOrOnline);
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('online', onVisibleOrOnline);
    }
    const timer = typeof setInterval === 'function'
      ? setInterval(() => {
        if (isVisible() && isOnline() && (syncCapability === 'supported' || isLocalStoreHidden())) {
          void syncLocalStoreNow();
        }
      }, PERIODIC_SYNC_MS)
      : null;

    if (getLocalSnapshotPrincipal()) {
      scheduleSync();
    }

    stopDriver = () => {
      clearRetryTimer();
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
