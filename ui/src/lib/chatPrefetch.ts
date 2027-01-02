// Idle-time warming of the conversations a reader is most likely to open next
// (docs/plans/local-sync-store.md section 4.4, Phase 2 step 1): fills the local
// message store with each known conversation's newest 50-row tail and paintable
// chrome, one at a time, using ONLY the non-renewing marked bootstrap read
// (`GET /api/sessions/:id/bootstrap` with `X-Avibe-Prefetch: 1`).
//
// Scope and gentleness rules:
//  * User lists only: main Bot, visible partners/Bots, Inbox, and sidebar topics
//    — never background or system Sessions.
//  * Bounded per opening of the page: 8 on loopback (the user's own computer),
//    at most 200 on remote origins, newest unstored chats first, then stale ones
//    whose known activity is newer than what the device holds.
//  * Gentle on the device and on the home: concurrency 1, cross-tab Web Locks
//    lease, ~1 s pause between network reads, and backoff when a response takes
//    longer than 2 s (or returns 429/503).
//  * Stops on any touch/pointer/keyboard/wheel input (2 s cooldown), during any
//    voice hold (`lib/backgroundWorkPause`), when hidden or offline, on a
//    metered/slow connection (`saveData`, `metered`, `cellular`, `slow-2g`/`2g`/`3g`),
//    or when the native shell (`window.avibeNative` capability `network: 1`)
//    has not yet answered or reports `expensive` or `constrained`.
//    An in-flight single bootstrap finishes safely under P1; no further read starts.
//  * Every failure is silent; 403/404 forgets that session (paced); 401 pauses
//    warming until the reader changes; transient errors (network/429/5xx) back off
//    exponentially without consuming the per-open budget. A reader change resets
//    every queue and source. If the local store cannot be read/claimed, nothing warms.

import type { WorkbenchSessionBootstrap } from '../context/ApiContext';
import { apiFetch } from './apiFetch';
import { isBackgroundWorkPaused, subscribeBackgroundWorkPause } from './backgroundWorkPause';
import { chatChromeFromBootstrap } from './chatSnapshots';
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from './localSnapshots';
import {
  beginLocalStoreRead,
  forgetLocalStoreSession,
  readLocalStoreWarmIndex,
  readLocalStoreWarmState,
  recordLocalStorePage,
  type LocalStoreWarmState,
} from './localStore';
import type { AvibeNative } from './native';

/** Loopback candidate cap: keep desktop localhost work small as before. */
export const CHAT_PREFETCH_CANDIDATES = 8;
/** Remote per-page-opening warm cap (iOS App, Home Screen app, remote browser). */
export const CHAT_PREFETCH_REMOTE_CANDIDATES = 200;
/** Strictly one bootstrap in flight at a time. */
export const CHAT_PREFETCH_CONCURRENCY = 1;
/** Pause between two real network bootstrap reads. */
export const CHAT_PREFETCH_PACE_MS = 1000;
/** A bootstrap slower than this means the home is busy: back off. */
export const CHAT_PREFETCH_SLOW_RESPONSE_MS = 2000;
/** Initial backoff after a slow (>2 s) or throttled (429/503) response. */
export const CHAT_PREFETCH_SLOW_BACKOFF_MS = 30_000;
const CHAT_PREFETCH_MAX_SLOW_BACKOFF_MS = 120_000;
/** Quiet period after any touch/pointer/keyboard/wheel interaction. */
export const CHAT_PREFETCH_INTERACTION_COOLDOWN_MS = 2000;
/** How long to wait for the native shell's initial `network.status` answer
 *  before falling back to existing behaviour. */
export const CHAT_PREFETCH_NATIVE_NETWORK_WAIT_MS = 5000;
const NATIVE_NETWORK_CHANGED_EVENT = 'avibe:native:network.changed';
const CHAT_PREFETCH_LOCK_RETRY_MS = 2000;
/** Transient retries per chat per page opening before giving up on that chat. */
const CHAT_PREFETCH_MAX_TRANSIENT_RETRIES = 2;
const WARM_LOCK_NAME = 'avibe.local-store.warm';
const IDLE_TIMEOUT_MS = 4000;
const IDLE_FALLBACK_MS = 1500;

export type ChatPrefetchCandidate = {
  sessionId: string;
  /** Newest known activity timestamp from Inbox or the topic list. */
  lastActivityAt?: string | null;
  visibility?: string | null;
};

export type ChatPrefetchSource = 'inbox' | 'bots' | 'topics';

export function isLoopbackOrigin(hostname?: string): boolean {
  const host = (hostname ?? (typeof window !== 'undefined' ? window.location?.hostname : '') ?? '').toLowerCase();
  return host === 'localhost'
    || host === '127.0.0.1'
    || host === '::1'
    || host === '[::1]'
    || host.endsWith('.localhost');
}

export function maxPrefetchCandidatesForOrigin(hostname?: string): number {
  return isLoopbackOrigin(hostname) ? CHAT_PREFETCH_CANDIDATES : CHAT_PREFETCH_REMOTE_CANDIDATES;
}

/** The chat page's bootstrap GET, declared a prefetch so it renews no session.
 *  Nothing else happens on the way: no draft bookkeeping, no error toast, no
 *  read cache. It rejects with the response status on a failure. */
async function fetchBootstrapForPrefetch(sessionId: string): Promise<WorkbenchSessionBootstrap> {
  const path = `/api/sessions/${encodeURIComponent(sessionId)}/bootstrap`;
  const response = await apiFetch(path, { headers: { 'X-Avibe-Prefetch': '1' }, unanswered: 'fail' });
  if (!response.ok) {
    throw Object.assign(new Error(`Prefetch failed: ${path} (${response.status})`), { status: response.status });
  }
  return response.json();
}

type NetworkInformationLike = Partial<EventTarget> & {
  saveData?: boolean;
  metered?: boolean;
  type?: string;
  effectiveType?: string;
};

const SLOW_EFFECTIVE_TYPES = new Set(['slow-2g', '2g', '3g']);

const networkInformation = (): NetworkInformationLike | undefined =>
  (globalThis.navigator as (Navigator & { connection?: NetworkInformationLike }) | undefined)?.connection;

type NativeNetworkStatus = {
  sequence: number;
  expensive: boolean;
  constrained: boolean;
};

type NativeNetworkState = 'uninitialized' | 'pending' | 'known' | 'fallback';

// Document-scoped native network status (capability `network: 1`). Never reset
// on reader changes because cellular / Low Data Mode is a property of the device.
let nativeNetworkState: NativeNetworkState = 'uninitialized';
let nativeNetworkSequence = -1;
let nativeNetworkBlocked = false;
let nativeNetworkTimer: ReturnType<typeof setTimeout> | null = null;

function nativeNetworkBridge(): AvibeNative | null {
  if (typeof window === 'undefined') return null;
  const candidate = window.avibeNative;
  if (
    candidate?.contract !== 1
    || (candidate.platform !== 'ios' && candidate.platform !== 'android')
    || typeof candidate.call !== 'function'
    || !candidate.capabilities
    || (candidate.capabilities.network ?? 0) < 1
  ) {
    return null;
  }
  return candidate;
}

function parseNativeNetworkStatus(payload: unknown): NativeNetworkStatus | null {
  if (!payload || typeof payload !== 'object') return null;
  const { sequence, expensive, constrained } = payload as {
    sequence?: unknown;
    expensive?: unknown;
    constrained?: unknown;
  };
  if (typeof sequence !== 'number' || !Number.isSafeInteger(sequence) || sequence < 0) return null;
  if (typeof expensive !== 'boolean' || typeof constrained !== 'boolean') return null;
  return { sequence, expensive, constrained };
}

function clearNativeNetworkTimer(): void {
  if (nativeNetworkTimer !== null) {
    clearTimeout(nativeNetworkTimer);
    nativeNetworkTimer = null;
  }
}

function nativeNetworkAllowsPrefetch(): boolean {
  if (!nativeNetworkBridge()) return true;
  if (nativeNetworkState === 'uninitialized' || nativeNetworkState === 'pending') return false;
  if (nativeNetworkState === 'known' && nativeNetworkBlocked) return false;
  return true;
}

function observeNativeNetworkStatus(payload: unknown, onChange: () => void): boolean {
  const status = parseNativeNetworkStatus(payload);
  if (!status) return false;
  if (status.sequence <= nativeNetworkSequence) return true;
  const wasAllowed = nativeNetworkAllowsPrefetch();
  clearNativeNetworkTimer();
  nativeNetworkSequence = status.sequence;
  nativeNetworkState = 'known';
  nativeNetworkBlocked = status.expensive || status.constrained;
  if (wasAllowed !== nativeNetworkAllowsPrefetch()) onChange();
  return true;
}

function startNativeNetworkWatch(native: AvibeNative, onChange: () => void): void {
  if (nativeNetworkState !== 'uninitialized') return;
  nativeNetworkState = 'pending';

  if (typeof window !== 'undefined') {
    window.addEventListener(NATIVE_NETWORK_CHANGED_EVENT, (event) => {
      observeNativeNetworkStatus((event as CustomEvent<unknown>).detail, onChange);
    });
  }

  const fallBack = () => {
    if (nativeNetworkState !== 'pending') return;
    clearNativeNetworkTimer();
    nativeNetworkState = 'fallback';
    onChange();
  };

  nativeNetworkTimer = setTimeout(fallBack, CHAT_PREFETCH_NATIVE_NETWORK_WAIT_MS);

  let statusCall: Promise<unknown>;
  try {
    statusCall = native.call<unknown>('network.status');
  } catch {
    fallBack();
    return;
  }
  void Promise.resolve(statusCall).then(
    (payload) => {
      if (!observeNativeNetworkStatus(payload, onChange)) fallBack();
    },
    () => {
      fallBack();
    },
  );
}

/** The connection may carry background warming: when the native shell offers
 *  `network: 1`, waits for its first status (5 s fallback) and stops on
 *  `expensive` or `constrained`; also respects `navigator.connection` where
 *  available (`saveData`, `metered`, `cellular`, `slow-2g`, `2g`, `3g`). */
function connectionAllowsPrefetch(): boolean {
  if (!nativeNetworkAllowsPrefetch()) return false;
  const connection = networkInformation();
  if (!connection) return true;
  if (connection.saveData === true || connection.metered === true) return false;
  if (connection.type === 'cellular') return false;
  if (typeof connection.effectiveType === 'string' && SLOW_EFFECTIVE_TYPES.has(connection.effectiveType)) return false;
  return true;
}

const pageVisible = () => typeof document === 'undefined' || document.visibilityState === 'visible';
const isOnline = () => typeof navigator === 'undefined' || navigator.onLine !== false;

type IdleScope = {
  requestIdleCallback?: (callback: () => void, options?: { timeout: number }) => number;
  cancelIdleCallback?: (handle: number) => void;
};

/** Run when the browser is idle, or after a short delay where it cannot say
 *  (Safari). Returns the cancel, for a caller that can go away first. */
export function whenIdle(run: () => void): () => void {
  const scope = globalThis as IdleScope;
  if (typeof scope.requestIdleCallback === 'function') {
    const handle = scope.requestIdleCallback(run, { timeout: IDLE_TIMEOUT_MS });
    return () => scope.cancelIdleCallback?.(handle);
  }
  const timer = setTimeout(run, IDLE_FALLBACK_MS);
  return () => clearTimeout(timer);
}

const errorStatus = (error: unknown): number | null => {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === 'number' ? status : null;
};

function compareIsoDesc(a: string | null | undefined, b: string | null | undefined): number {
  const hasA = Boolean(a);
  const hasB = Boolean(b);
  if (hasA !== hasB) return hasA ? -1 : 1;
  if (!a || !b || a === b) return 0;
  const ta = Date.parse(a);
  const tb = Date.parse(b);
  if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return tb - ta;
  return a < b ? 1 : -1;
}

function isStrictlyNewer(knownAt: string | null | undefined, storedAt: string | null | undefined): boolean {
  if (!knownAt) return false;
  if (!storedAt) return true;
  const tk = Date.parse(knownAt);
  const ts = Date.parse(storedAt);
  if (Number.isFinite(tk) && Number.isFinite(ts)) return tk > ts;
  return knownAt > storedAt;
}

function laterActivity(a: string | null | undefined, b: string | null | undefined): string | null {
  if (!a) return b ?? null;
  if (!b) return a;
  return isStrictlyNewer(b, a) ? b : a;
}

type NormalizedCandidate = {
  sessionId: string;
  lastActivityAt: string | null;
  order: number;
};

type Queued = {
  sessionId: string;
  refresh: boolean;
  knownActivityAt: string | null;
  attemptKey: string;
};

// Per reader / document state. Reset whenever the active reader changes so one
// reader's IDs or limits never carry over to another.
let activeReader: string | null = getLocalSnapshotPrincipal();
const sourceCandidates = new Map<ChatPrefetchSource, readonly NormalizedCandidate[]>();
const attempted = new Set<string>();
const failureCounts = new Map<string, number>();
const refreshed = new Set<string>();
let fetchedInDocument = 0;
let authStopped = false;
let queue: Queued[] = [];
let active = 0;
let needsPlan = false;
let cancelPendingIdle: (() => void) | null = null;
let resumeTimer: ReturnType<typeof setTimeout> | null = null;
let interactionPausedUntil = 0;
let paceUntil = 0;
let slowBackoffUntil = 0;
let consecutiveSlow = 0;
let latestPinned: string | null = null;
let latestOpen: string | null = null;
let watchingConditions = false;

function clearScheduledTimers(): void {
  if (cancelPendingIdle) {
    cancelPendingIdle();
    cancelPendingIdle = null;
  }
  if (resumeTimer !== null) {
    clearTimeout(resumeTimer);
    resumeTimer = null;
  }
}

function resetForReader(nextReader: string | null): void {
  activeReader = nextReader;
  needsPlan = false;
  clearScheduledTimers();
  sourceCandidates.clear();
  attempted.clear();
  failureCounts.clear();
  refreshed.clear();
  fetchedInDocument = 0;
  authStopped = false;
  queue = [];
  interactionPausedUntil = 0;
  paceUntil = 0;
  slowBackoffUntil = 0;
  consecutiveSlow = 0;
  latestPinned = null;
  latestOpen = null;
}

function blockedUntilMs(now = Date.now()): number {
  return Math.max(interactionPausedUntil, paceUntil, slowBackoffUntil) - now;
}

function environmentAllowsPrefetch(): boolean {
  return Boolean(getLocalSnapshotPrincipal())
    && !authStopped
    && pageVisible()
    && isOnline()
    && !isBackgroundWorkPaused()
    && connectionAllowsPrefetch();
}

function conditionsAllowPrefetchNow(): boolean {
  return environmentAllowsPrefetch() && blockedUntilMs() <= 0;
}

function hasPendingWork(): boolean {
  return queue.length > 0 || (needsPlan && (sourceCandidates.size > 0 || Boolean(latestPinned)));
}

function scheduleResumeAfter(delayMs: number): void {
  if (resumeTimer !== null) {
    clearTimeout(resumeTimer);
    resumeTimer = null;
  }
  const wait = Math.max(1, delayMs);
  resumeTimer = setTimeout(() => {
    resumeTimer = null;
    if (hasPendingWork()) schedule();
    else offer();
  }, wait);
}

function onUserInteraction(): void {
  interactionPausedUntil = Date.now() + CHAT_PREFETCH_INTERACTION_COOLDOWN_MS;
  if (cancelPendingIdle) {
    cancelPendingIdle();
    cancelPendingIdle = null;
  }
  if (hasPendingWork() || sourceCandidates.size > 0 || latestPinned) {
    scheduleResumeAfter(CHAT_PREFETCH_INTERACTION_COOLDOWN_MS);
  }
}

function watchConditions(): void {
  if (watchingConditions) return;
  watchingConditions = true;
  const offerAgain = () => {
    if (environmentAllowsPrefetch()) {
      offer();
    } else {
      clearScheduledTimers();
    }
  };
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', offerAgain);
    document.addEventListener('pointerdown', onUserInteraction, { capture: true, passive: true });
    document.addEventListener('touchstart', onUserInteraction, { capture: true, passive: true });
    document.addEventListener('keydown', onUserInteraction, { capture: true, passive: true });
    document.addEventListener('wheel', onUserInteraction, { capture: true, passive: true });
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('online', offerAgain);
  }
  networkInformation()?.addEventListener?.('change', offerAgain);
  const nativeNetwork = nativeNetworkBridge();
  if (nativeNetwork) startNativeNetworkWatch(nativeNetwork, offerAgain);
  subscribeBackgroundWorkPause(offerAgain);
  subscribeLocalSnapshotPrincipal((nextReader) => {
    if (nextReader !== activeReader) resetForReader(nextReader);
  });
}

function normalizeCandidates(
  entries: readonly (string | ChatPrefetchCandidate)[],
): NormalizedCandidate[] {
  const out: NormalizedCandidate[] = [];
  for (let i = 0; i < entries.length; i += 1) {
    const entry = entries[i];
    if (typeof entry === 'string') {
      if (entry) out.push({ sessionId: entry, lastActivityAt: null, order: i });
      continue;
    }
    if (!entry || !entry.sessionId) continue;
    if (entry.visibility === 'background' || entry.visibility === 'system') continue;
    out.push({
      sessionId: entry.sessionId,
      lastActivityAt: entry.lastActivityAt ?? null,
      order: i,
    });
  }
  return out;
}

function mergedCandidates(): NormalizedCandidate[] {
  const byId = new Map<string, NormalizedCandidate>();
  // Priority order when timestamps are missing: inbox, then bots, then topics.
  let order = 0;
  for (const source of ['inbox', 'bots', 'topics'] as const) {
    const list = sourceCandidates.get(source);
    if (!list) continue;
    for (const item of list) {
      const existing = byId.get(item.sessionId);
      if (!existing) {
        byId.set(item.sessionId, {
          sessionId: item.sessionId,
          lastActivityAt: item.lastActivityAt,
          order: order++,
        });
      } else {
        existing.lastActivityAt = laterActivity(existing.lastActivityAt, item.lastActivityAt);
      }
    }
  }
  return [...byId.values()];
}

/** Offer conversation candidates from one named user surface (for example the
 *  sidebar topic list or visible partner roster) without disturbing other
 *  surfaces' candidates. Pass an empty list when a surface discards its rows. */
export function offerChatPrefetchSource(
  source: ChatPrefetchSource,
  candidates: readonly (string | ChatPrefetchCandidate)[],
): void {
  const currentReader = getLocalSnapshotPrincipal();
  if (currentReader !== activeReader) resetForReader(currentReader);
  watchConditions();
  const normalized = normalizeCandidates(candidates);
  if (normalized.length === 0) sourceCandidates.delete(source);
  else sourceCandidates.set(source, normalized);
  offer();
}

/** Offer the Inbox's Sessions, newest first. Unstored conversations are warmed
 *  first, then stale ones, in idle time, one at a time. ``pinned`` (the main
 *  Bot's Session) goes first and is refreshed even when stored; ``open`` is the
 *  chat on screen, which keeps its own record current and is not taken. */
export function prefetchChatSnapshots(
  sessionIds: readonly (string | ChatPrefetchCandidate)[],
  {
    pinned = null,
    open = null,
    bots,
  }: {
    pinned?: string | null;
    open?: string | null;
    bots?: readonly (string | ChatPrefetchCandidate)[];
  } = {},
): void {
  const currentReader = getLocalSnapshotPrincipal();
  if (currentReader !== activeReader) resetForReader(currentReader);
  watchConditions();
  const limit = maxPrefetchCandidatesForOrigin();
  sourceCandidates.set('inbox', normalizeCandidates(sessionIds).slice(0, limit));
  if (bots !== undefined) {
    const normalizedBots = normalizeCandidates(bots);
    if (normalizedBots.length > 0) sourceCandidates.set('bots', normalizedBots);
    else sourceCandidates.delete('bots');
  }
  latestPinned = pinned;
  latestOpen = open;
  offer();
}

function attemptKeyOf(sessionId: string, knownActivityAt: string | null): string {
  return `${sessionId}\n${knownActivityAt ?? ''}`;
}

function buildQueue(
  candidates: readonly NormalizedCandidate[],
  warmIndex: ReadonlyMap<string, LocalStoreWarmState>,
  limit: number,
): void {
  const pinned = latestPinned;
  if (pinned && !refreshed.has(pinned)) {
    refreshed.add(pinned);
    attempted.add(attemptKeyOf(pinned, null));
    const queuedIdx = queue.findIndex((item) => item.sessionId === pinned);
    if (queuedIdx !== -1) queue.splice(queuedIdx, 1);
    queue.unshift({
      sessionId: pinned,
      refresh: true,
      knownActivityAt: null,
      attemptKey: attemptKeyOf(pinned, null),
    });
  }

  const unstored: NormalizedCandidate[] = [];
  const stale: NormalizedCandidate[] = [];
  for (const candidate of candidates) {
    if (candidate.sessionId === pinned && refreshed.has(pinned)) continue;
    const warm = warmIndex.get(candidate.sessionId);
    if (!warm || !warm.paintable) {
      unstored.push(candidate);
    } else if (isStrictlyNewer(candidate.lastActivityAt, warm.lastActiveAt)) {
      stale.push(candidate);
    }
  }

  const byNewest = (a: NormalizedCandidate, b: NormalizedCandidate) => {
    const cmp = compareIsoDesc(a.lastActivityAt, b.lastActivityAt);
    return cmp !== 0 ? cmp : a.order - b.order;
  };
  unstored.sort(byNewest);
  stale.sort(byNewest);

  const queuedIds = new Set(queue.map((item) => item.sessionId));
  const eligible = [...unstored, ...stale].filter((candidate) => {
    const key = attemptKeyOf(candidate.sessionId, candidate.lastActivityAt);
    return !attempted.has(key) && !queuedIds.has(candidate.sessionId);
  });
  const remainingBudget = Math.max(0, limit - fetchedInDocument - queue.length);
  for (const candidate of eligible.slice(0, remainingBudget)) {
    const key = attemptKeyOf(candidate.sessionId, candidate.lastActivityAt);
    attempted.add(key);
    queuedIds.add(candidate.sessionId);
    const warm = warmIndex.get(candidate.sessionId);
    const isStaleRefresh = Boolean(warm?.paintable && isStrictlyNewer(candidate.lastActivityAt, warm.lastActiveAt));
    queue.push({
      sessionId: candidate.sessionId,
      refresh: isStaleRefresh,
      knownActivityAt: candidate.lastActivityAt,
      attemptKey: key,
    });
  }
}

function offer(): void {
  if (sourceCandidates.size === 0 && !latestPinned) return;
  needsPlan = true;
  if (!environmentAllowsPrefetch()) return;
  if (fetchedInDocument >= maxPrefetchCandidatesForOrigin()) return;
  schedule();
}

function schedule(): void {
  if (cancelPendingIdle || active >= CHAT_PREFETCH_CONCURRENCY || !hasPendingWork()) return;
  if (!environmentAllowsPrefetch()) return;
  if (fetchedInDocument >= maxPrefetchCandidatesForOrigin()) {
    queue = [];
    needsPlan = false;
    return;
  }
  const waitMs = blockedUntilMs();
  if (waitMs > 0) {
    scheduleResumeAfter(waitMs);
    return;
  }
  cancelPendingIdle = whenIdle(() => {
    cancelPendingIdle = null;
    void pump();
  });
}

function returnQueueToUntried(): void {
  for (const item of queue.splice(0)) {
    attempted.delete(item.attemptKey);
    if (item.refresh && item.sessionId === latestPinned) refreshed.delete(item.sessionId);
  }
}

async function pump(): Promise<void> {
  // Conditions may have changed since the Sessions were offered. What is left
  // goes back to untried, and the next page show, interaction idle, hold release,
  // or connection change offers it again.
  if (!environmentAllowsPrefetch()) {
    returnQueueToUntried();
    return;
  }
  const waitMs = blockedUntilMs();
  if (waitMs > 0) {
    scheduleResumeAfter(waitMs);
    return;
  }
  if (active >= CHAT_PREFETCH_CONCURRENCY) return;
  const limit = maxPrefetchCandidatesForOrigin();
  if (fetchedInDocument >= limit) {
    queue = [];
    needsPlan = false;
    return;
  }

  active += 1;
  try {
    const readerAtStart = getLocalSnapshotPrincipal();
    if (!readerAtStart) return;
    if (needsPlan) {
      needsPlan = false;
      const warmIndex = await readLocalStoreWarmIndex();
      if (getLocalSnapshotPrincipal() !== readerAtStart) return;
      if (warmIndex === null) {
        // Store cannot be read or claimed (e.g. IndexedDB blocked): never warm
        // into a store that would drop every fetched response, and give queued
        // items back so they can warm if the store later becomes readable.
        returnQueueToUntried();
        return;
      }
      if (!environmentAllowsPrefetch()) {
        returnQueueToUntried();
        needsPlan = true;
        return;
      }
      buildQueue(mergedCandidates(), warmIndex, maxPrefetchCandidatesForOrigin());
    }
    while (queue.length > 0) {
      if (fetchedInDocument >= maxPrefetchCandidatesForOrigin()) {
        queue = [];
        needsPlan = false;
        return;
      }
      const item = queue.shift()!;
      // The chat on screen keeps its own record current.
      if (item.sessionId === latestOpen && (item.refresh || item.sessionId === latestPinned)) continue;
      const fetched = await prefetchOne(item);
      // After a real network fetch (or pause/lock contention), stop this idle slice
      // and wait for the pace/backoff timer + next idle slot. If the item was already
      // fresh on disk and skipped locally, move straight to the next candidate.
      if (fetched || !conditionsAllowPrefetchNow() || getLocalSnapshotPrincipal() !== readerAtStart) {
        return;
      }
    }
  } finally {
    active -= 1;
    schedule();
  }
}

async function withWarmLock(run: () => Promise<void>): Promise<boolean> {
  const locks = (globalThis.navigator as (Navigator & {
    locks?: {
      request?: (
        name: string,
        options: { ifAvailable?: boolean },
        callback: (lock: unknown | null) => Promise<void> | void,
      ) => Promise<void>;
    };
  }) | undefined)?.locks;
  if (!locks || typeof locks.request !== 'function') {
    await run();
    return true;
  }
  let acquired = false;
  try {
    await locks.request(WARM_LOCK_NAME, { ifAvailable: true }, async (lock) => {
      if (!lock) return;
      acquired = true;
      await run();
    });
  } catch {
    // If Web Locks is blocked or unavailable in this context, fall back to
    // local concurrency-1 execution rather than stalling warming forever.
    if (!acquired) {
      await run();
      return true;
    }
  }
  return acquired;
}

/** Returns true when a network fetch was attempted (or deferred due to lock/pause),
 *  false when the session was skipped locally because it was already fresh. */
async function prefetchOne(item: Queued): Promise<boolean> {
  const { sessionId, refresh, knownActivityAt } = item;
  const readerAtStart = getLocalSnapshotPrincipal();
  if (!readerAtStart) return false;
  const isPinnedRefresh = refresh && sessionId === latestPinned;

  // Re-check disk freshness right before fetching: the user may have opened
  // this conversation or a live stream may have updated it while it waited.
  if (!isPinnedRefresh) {
    const warm = await readLocalStoreWarmState(sessionId);
    if (getLocalSnapshotPrincipal() !== readerAtStart) return true;
    if (warm?.paintable && (!knownActivityAt || !isStrictlyNewer(knownActivityAt, warm.lastActiveAt))) {
      return false;
    }
  }

  if (getLocalSnapshotPrincipal() !== readerAtStart) return true;
  if (!environmentAllowsPrefetch()) {
    attempted.delete(item.attemptKey);
    if (isPinnedRefresh) refreshed.delete(sessionId);
    returnQueueToUntried();
    return true;
  }
  if (!conditionsAllowPrefetchNow()) {
    queue.unshift(item);
    return true;
  }
  if (fetchedInDocument >= maxPrefetchCandidatesForOrigin()) return true;

  let attemptedFetch = false;
  const acquired = await withWarmLock(async () => {
    if (getLocalSnapshotPrincipal() !== readerAtStart) return;
    if (!environmentAllowsPrefetch()) {
      attempted.delete(item.attemptKey);
      if (isPinnedRefresh) refreshed.delete(sessionId);
      returnQueueToUntried();
      return;
    }
    if (!conditionsAllowPrefetchNow()) {
      queue.unshift(item);
      return;
    }
    attemptedFetch = true;
    // Noted as the request starts, like the chat page's own. The store's fences
    // void the answer if the reader changed, the store was cleared, or the
    // Session was forgotten while it was out, and P1 keeps any newer copy the
    // open chat wrote meanwhile, so a refresh may simply write.
    const stored = beginLocalStoreRead(sessionId);
    const startedAt = Date.now();
    try {
      const bootstrap = await fetchBootstrapForPrefetch(sessionId);
      const elapsed = Date.now() - startedAt;
      await recordLocalStorePage(stored, { kind: 'tail' }, bootstrap, bootstrap.session, chatChromeFromBootstrap(bootstrap));
      if (getLocalSnapshotPrincipal() !== readerAtStart) return;
      fetchedInDocument += 1;
      if (elapsed > CHAT_PREFETCH_SLOW_RESPONSE_MS) {
        consecutiveSlow += 1;
        const backoff = Math.min(
          CHAT_PREFETCH_SLOW_BACKOFF_MS * (2 ** (consecutiveSlow - 1)),
          CHAT_PREFETCH_MAX_SLOW_BACKOFF_MS,
        );
        slowBackoffUntil = Date.now() + backoff;
      } else {
        consecutiveSlow = 0;
        paceUntil = Date.now() + CHAT_PREFETCH_PACE_MS;
      }
    } catch (error) {
      if (getLocalSnapshotPrincipal() !== readerAtStart) return;
      const status = errorStatus(error);
      const elapsed = Date.now() - startedAt;
      if (status === 401) {
        authStopped = true;
        returnQueueToUntried();
        return;
      }
      if (status === 403 || status === 404) {
        fetchedInDocument += 1;
        await forgetLocalStoreSession(sessionId);
        if (getLocalSnapshotPrincipal() !== readerAtStart) return;
        if (elapsed > CHAT_PREFETCH_SLOW_RESPONSE_MS) {
          consecutiveSlow += 1;
          const backoff = Math.min(
            CHAT_PREFETCH_SLOW_BACKOFF_MS * (2 ** (consecutiveSlow - 1)),
            CHAT_PREFETCH_MAX_SLOW_BACKOFF_MS,
          );
          slowBackoffUntil = Date.now() + backoff;
        } else {
          paceUntil = Date.now() + CHAT_PREFETCH_PACE_MS;
        }
        return;
      }
      // Every other failure (unreachable home / network error / 429 / 5xx / etc.):
      // back off without consuming the per-open budget, and retry up to a small
      // per-chat limit at the back of the queue (never resetting `refreshed` so a
      // failing main Bot cannot starve other chats).
      consecutiveSlow += 1;
      const backoff = Math.min(
        CHAT_PREFETCH_SLOW_BACKOFF_MS * (2 ** (consecutiveSlow - 1)),
        CHAT_PREFETCH_MAX_SLOW_BACKOFF_MS,
      );
      slowBackoffUntil = Date.now() + backoff;
      const fails = (failureCounts.get(item.attemptKey) ?? 0) + 1;
      failureCounts.set(item.attemptKey, fails);
      if (fails <= CHAT_PREFETCH_MAX_TRANSIENT_RETRIES) {
        queue.push(item);
      }
    }
  });

  if (!acquired && getLocalSnapshotPrincipal() === readerAtStart) {
    // Another tab is currently warming: keep the item for a later idle window.
    queue.unshift(item);
    paceUntil = Math.max(paceUntil, Date.now() + CHAT_PREFETCH_LOCK_RETRY_MS);
    return true;
  }
  return attemptedFetch;
}
