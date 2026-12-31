// The local message store: every transcript page and streamed row this client
// receives, kept in IndexedDB so conversations can open from the device and be
// read offline (docs/plans/local-sync-store.md, Phase 1). This module writes
// through what the client already reads; reading from it is the chat page's job.
//
// The rules that matter, each owned here:
//
//  * One reader at a time. The store belongs to the reader the snapshot store
//    names (lib/localSnapshots). A different reader, a sign-out, a revocation, an
//    authorization change, an expired session, or a newer sign-out generation
//    from any tab, of any build since #3228, empties it before anything else is
//    read or written.
//  * P1, last observed wins per row. Every row carries ``observedAt``: when the
//    request that returned it started, or when the event that carried it
//    arrived. A write replaces or deletes a row only when it is not older, and a
//    delete leaves a tombstone so an older answer still in flight cannot bring
//    the row back.
//  * P2, a page speaks only for what it proves. It replaces the rows inside its
//    reach: from its first row, or the start of history when nothing is older,
//    to its last row, or the open end when it is a tail. Coverage (./ranges) is
//    recorded from what it returned and joins other ranges only where they share
//    keys.
//  * Best effort. A missing, blocked, full, or corrupt database means the client
//    behaves as it did without this store; nothing here throws to a caller.

import type { SessionSpeed, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { revisionOf, shouldAcceptIncomingRevision } from '../messageRevision';
import { botHandleForSessionId, botSessionIdForHandle, isBotSessionId, MAIN_BOT_SESSION_ID } from '../bots';
import { isDetailMessage, isTranscriptMessage } from '../chatMessageTypes';
import type { RowSpeaker, RowSummary } from '../conversationRowSummary';
import { createIndexedDbOpener } from '../idbOpen';
import { specFor } from '../messageTypes';
import {
  getLocalSnapshotPrincipal,
  registerLocalSnapshotClearHook,
  subscribeLocalSnapshotPrincipal,
} from '../localSnapshots';
import { isStandalonePwa } from '../platform';
import { readSignOutGeneration, SIGN_OUT_GENERATION_KEY } from '../signOutGeneration';
import {
  type CoverageRange,
  type OrderKey,
  type PageReach,
  compareKeys,
  contiguousSpanAt,
  extendPulledTailCoverage,
  extendTailCoverage,
  isCovered,
  isKeyVerifiedInSpan,
  markRangesUnverified,
  mergePageCoverage,
  orderKeyOf,
  withinReach,
} from './ranges';
import {
  STORE_HOT_DROP_KEY,
  STORE_HOT_EPOCH_KEY,
  bumpLocalStoreHotEpoch,
  getLocalStoreAuthCheckHook,
  isLocalStoreHidden,
  isLocalStoreSyncEnabledMirrored,
  readLatestHotDropToken,
  readLocalStoreHotDropsSince,
  readLocalStoreHotEpoch,
  recordLocalStoreHotDrops,
  setLocalStoreHiddenMirror,
  setLocalStoreSyncEnabledMirror,
} from './syncBridge';
export { isLocalStoreHidden } from './syncBridge';

const DB_NAME = 'avibe-local-store';
const DB_VERSION = 1;
const META = 'meta';
const SESSIONS = 'sessions';
const MESSAGES = 'messages';
const RANGES = 'ranges';
const TOMBSTONES = 'tombstones';
const ALL_STORES = [META, SESSIONS, MESSAGES, RANGES, TOMBSTONES] as const;
const BY_SESSION = 'bySession';
const BY_OBSERVED = 'byObserved';

/** Bumped by hand when a stored shape changes; a store written under another
 *  schema is emptied when it is opened. */
const STORE_SCHEMA = 1;
/** An answer whose request started longer ago than this is dropped, which
 *  bounds how long a tombstone has to outlive the row it removed. */
export const LOCAL_STORE_MAX_ANSWER_AGE_MS = 2 * 60 * 1000;
const TOMBSTONE_TTL_MS = 10 * 60 * 1000;
/** Decision D2: 1 GB, or half the origin quota when that is smaller. */
export const LOCAL_STORE_BUDGET_BYTES = 1024 * 1024 * 1024;
/** Eviction stops this far under the budget so it does not run on every write. */
const EVICTION_TARGET = 0.9;
const BUDGET_CHECK_INTERVAL_MS = 30 * 1000;
/** The most recently active sessions, evicted only after every other one
 *  (and before pinned sessions and the main Bot's). */
const PROTECTED_RECENT_SESSIONS = 40;

type Meta = {
  key: 'reader';
  /** Null while the store belongs to no one: after a sign-out, a revocation, or an expiry. */
  reader: string | null;
  schema: number;
  /** Advanced by every wipe in any tab; mirrored in localStorage (``STORE_EPOCH_KEY``). */
  epoch: number;
  signOutGeneration: number;
  persisted: boolean | null;
  /** True once this reader has successfully spoken to Phase 2 sync endpoints. */
  syncEnabled?: boolean;
  /** Server change-log incarnation; a change rotates all cursors and marks ranges unverified. */
  incarnation?: string | null;
  /** Reader's last confirmed instance role; any change wipes the whole store before showing data. */
  instanceRole?: string | null;
  /** Last sync `access_digest`; a change re-enumerates readable sessions in snapshot mode. */
  accessDigest?: string | null;
  /** Opaque sealed cursor for incremental `GET /api/sync/sessions`. */
  sessionsCursor?: string | null;
  /** Opaque continuation token while a multi-page snapshot is in progress. */
  snapshotAfter?: string | null;
  /** Pinned opaque `resume_cursor` for the in-progress snapshot. */
  snapshotResumeCursor?: string | null;
  /** True while the store is hidden pending `POST /api/sync/visible` (D7 expiry or D8 auth change). */
  hiddenUntilVerified?: boolean;
};
type StoredSession = {
  id: string;
  /** Null while only rows of the session have arrived, before any session read. */
  row: WorkbenchSession | null;
  observedAt: number;
  /** Timestamp of the newest local metadata patch (title/pin/route/move).
   *  Stops older in-flight page/session reads from overwriting newer local
   *  patches while keeping `observedAt` strictly for authoritative visibility proofs. */
  patchedAt?: number;
  touchedAt: number;
  lastActiveAt: string;
  /** Newest activity actually covered by stored transcript rows or a tail page.
   *  Never advanced by session-only metadata reads (`recordLocalStoreSession`),
   *  so a session status probe cannot mask missing messages from idle warming. */
  transcriptActiveAt?: string;
  bytes: number;
  /** Attachments shown in the session, by media URL, least recently stored first. */
  media?: Record<string, LocalStoreMediaMeta>;
  /** What the session's last bootstrap said around its transcript, and when
   *  that bootstrap went out. Ordered on its own: a session read carries no
   *  chrome, so one that answered first does not void a bootstrap's. */
  chrome?: LocalStoreChatChrome;
  chromeObservedAt?: number;
  /** When the newest answer that says ``chrome.details_hidden`` went out: every page of history says it, not the bootstrap alone. */
  detailsObservedAt?: number;
  /** Opaque sealed cursor for `GET /api/sessions/:id/changes?since=...`. */
  syncCursor?: string | null;
  /** True only when `syncCursor` was established from a tail read (bootstrap/tail
   *  page) so `/changes` pulls may safely extend tail coverage. Cursors adopted
   *  from `before`/`around` pages cannot stretch over unfetched newer rows. */
  cursorAtTail?: boolean;
  /** The continuous stream token under which this room was last pulled to end
   *  via `/changes` (or had its first cursor established). Older ranges count as
   *  verified for local-only scroll-up only while this matches `currentStreamToken()`. */
  syncedStreamToken?: string | null;
  /** Last confirmed per-room visibility role; any change purges cached rows before showing. */
  roomRole?: string | null;
  /** Last confirmed per-room `details_hidden` policy from sync; any change purges cached rows. */
  detailsHidden?: boolean;
};
type StoredMessage = {
  id: string;
  sessionId: string;
  orderAt: string;
  row: WorkbenchMessage;
  observedAt: number;
  bytes: number;
};
/** A page that landed: what it proved, and when it was read. A row a newer
 *  page's reach left out stays out, even when no copy of it was stored to
 *  tombstone. Kept only as long as an older answer could still land. */
type Watermark = { low: OrderKey | null; high: OrderKey | null; observedAt: number };
/** ``forgottenAt``: the session was forgotten then (in any tab). It stays on
 *  the record, through later writes, until no answer read before it can still
 *  land; ``ranges`` hold only what was written since. An answer read
 *  before it may not bring it back; the marker outlives every such answer.
 *  ``tailGap``: true when a streamed row landed above the newest covered range
 *  (e.g. after a stream disconnect) and no newer tail page has closed it yet. */
type StoredRanges = {
  sessionId: string;
  ranges: CoverageRange[];
  watermarks?: Watermark[];
  forgottenAt?: number;
  /** Per-room fence set when a room's transcript is purged for a role or
   *  `details_hidden` change: any read started before this is refused. */
  purgedAt?: number;
  tailGap?: boolean;
};
type Tombstone = { id: string; sessionId: string; observedAt: number };

// ---------------------------------------------------------------------------
// Database

const openDb = createIndexedDbOpener({
  name: DB_NAME,
  version: DB_VERSION,
  onUpgrade: (db) => {
    if (!db.objectStoreNames.contains(META)) db.createObjectStore(META, { keyPath: 'key' });
    if (!db.objectStoreNames.contains(SESSIONS)) db.createObjectStore(SESSIONS, { keyPath: 'id' });
    if (!db.objectStoreNames.contains(MESSAGES)) {
      db.createObjectStore(MESSAGES, { keyPath: 'id' }).createIndex(BY_SESSION, ['sessionId', 'orderAt', 'id']);
    }
    if (!db.objectStoreNames.contains(RANGES)) db.createObjectStore(RANGES, { keyPath: 'sessionId' });
    if (!db.objectStoreNames.contains(TOMBSTONES)) {
      const tombstones = db.createObjectStore(TOMBSTONES, { keyPath: 'id' });
      tombstones.createIndex(BY_SESSION, 'sessionId');
      tombstones.createIndex(BY_OBSERVED, 'observedAt');
    }
  },
});

function settle<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function done(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    // A failed request's error event reaches the transaction before it aborts
    // and before ``tx.error`` is set, so keep the first one for the abort to
    // report: a quota failure must still read as one.
    let requestError: DOMException | null = null;
    tx.oncomplete = () => resolve();
    tx.onerror = (event) => {
      requestError ??= (event.target as IDBRequest | null)?.error ?? null;
    };
    tx.onabort = () => reject(tx.error ?? requestError);
  });
}

function isQuotaError(error: unknown): boolean {
  return error instanceof DOMException
    && (error.name === 'QuotaExceededError' || error.name === 'NS_ERROR_DOM_QUOTA_REACHED');
}

/** What a transaction does when it runs out of space: evict one session and
 *  retry once, then wipe (``evict``); wipe at once (``wipe``); or give up
 *  (``none``), which the wipe itself does, since wiping again from there could
 *  never end. */
type QuotaRecovery = 'evict' | 'wipe' | 'none';

/** Run ``work`` in one transaction over ``stores``. Null when the database is
 *  unavailable or the work failed. */
async function transact<T>(
  mode: IDBTransactionMode,
  stores: readonly string[],
  work: (tx: IDBTransaction) => Promise<T> | T,
  { onQuota = 'evict' }: { onQuota?: QuotaRecovery } = {},
): Promise<T | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(stores as string[], mode);
    const result = await work(tx);
    await done(tx);
    return result;
  } catch (error) {
    if (!isQuotaError(error) || onQuota === 'none') return null;
    if (onQuota === 'evict' && (await evictForSpace(true))) return transact(mode, stores, work, { onQuota: 'wipe' });
    await wipe(keepableReader());
    return null;
  }
}

const textEncoder = new TextEncoder();

const byteSize = (value: unknown): number => {
  try {
    return textEncoder.encode(JSON.stringify(value)).length;
  } catch {
    return 0;
  }
};

// ---------------------------------------------------------------------------
// The reader, and every fence that voids a write
//
// The database is shared by every tab of the origin, so the fences that decide
// whether a write may land live in it too. ``meta`` names the reader the store
// belongs to and its epoch: a counter every wipe in any tab advances. The same
// counter is mirrored in localStorage, which a read can note synchronously when
// it starts; its answer is written only if ``meta`` still names the same reader
// at the same epoch, checked inside the write's own transaction. The in-memory
// fences below only drop doomed writes early.

const STORE_EPOCH_KEY = 'avibe.local-store.epoch.v1';

function readStoreEpoch(): number {
  try {
    const raw = window.localStorage.getItem(STORE_EPOCH_KEY);
    const value = raw === null ? 0 : Number(raw);
    return Number.isFinite(value) ? value : 0;
  } catch {
    return 0;
  }
}

function writeStoreEpoch(epoch: number): void {
  try {
    window.localStorage.setItem(STORE_EPOCH_KEY, String(epoch));
  } catch {
    // Without localStorage no read can note the epoch, so writes are refused
    // (``writerFor``): the store stays empty rather than unfenced.
  }
}

/** A new epoch above both the mirror and ``meta``'s own: the mirror may have
 *  been cleared on its own, and an epoch must never repeat. */
function nextStoreEpoch(meta: Meta | undefined): number {
  const next = Math.max(readStoreEpoch(), meta?.epoch ?? 0) + 1;
  writeStoreEpoch(next);
  return next;
}

// Set, synchronously, when a wipe starts and removed once it has committed. A
// wipe the page did not live to finish (a navigation, a closed tab) is
// therefore finished by the next claim, in any document, before anything is
// read or written.
const WIPE_PENDING_KEY = 'avibe.local-store.wipe-pending.v1';

function markWipePending(): string {
  const token = `${Date.now()}:${Math.random().toString(36).slice(2)}`;
  try {
    window.localStorage.setItem(WIPE_PENDING_KEY, token);
  } catch {
    // Without localStorage the store takes no writes anyway (``writeStoreEpoch``).
  }
  return token;
}

function wipePending(): boolean {
  try {
    return window.localStorage.getItem(WIPE_PENDING_KEY) !== null;
  } catch {
    return false;
  }
}

function settleWipePending(token: string | null): void {
  try {
    if (token === null || window.localStorage.getItem(WIPE_PENDING_KEY) === token) window.localStorage.removeItem(WIPE_PENDING_KEY);
  } catch {
    // Nothing more to do.
  }
}

const getMeta = (tx: IDBTransaction) => settle(tx.objectStore(META).get('reader') as IDBRequest<Meta | undefined>);

function putMeta(tx: IDBTransaction, fields: Omit<Meta, 'key' | 'schema'>): void {
  tx.objectStore(META).put({ key: 'reader', schema: STORE_SCHEMA, ...fields } satisfies Meta);
}

/** Whether, inside ``tx``, the store still belongs to ``reader`` at ``epoch``. */
async function metaAdmits(tx: IDBTransaction, reader: string, epoch: number): Promise<boolean> {
  const meta = await getMeta(tx);
  return !!meta && meta.reader === reader && meta.epoch === epoch && meta.schema === STORE_SCHEMA
    && meta.signOutGeneration === readSignOutGeneration();
}

// Names the event stream rows are arriving on. A reconnect, a resumed page, or
// a recovered controller leg starts a new one: whatever the old one would have
// delivered may be missing, so no range keeps a tail claim across it.
const documentId = Math.random().toString(36).slice(2);
let streamEpoch = 0;
const currentStreamToken = () => `${documentId}:${streamEpoch}`;
// Whether the event stream is connected now. While it is not, nothing would
// deliver a newer row, so no page earns a tail claim and none is extended.
let streamLive = false;

// Sessions this document started a page read for, and when. A row streamed
// while such a read is out is kept even though the session has no stored range
// yet: the page lands after it, and its tail coverage reaches over it.
const pendingReads = new Map<string, number>();

// The store is claimed for a reader only when this document names one: the
// snapshot store's principal, which the server confirmed or the boot replayed.
// Nothing else takes the store over, so a tab still naming an old reader cannot
// empty and claim a store another tab claimed for the reader signed in now.
/** A claim that landed. When it had to empty the store it moved the epoch from
 *  ``from`` to ``epoch``; a read this document started just before, for the
 *  same reader, belongs to the claimed store rather than to the emptied one. */
type Claimed = { from: number; epoch: number };
let claim: { reader: string; promise: Promise<Claimed | null> } | null = null;

/** Claim the store for ``reader``: empty it first when it belongs to no one or
 *  someone else, was written under another schema, or predates a newer sign-out. */
function claimReader(reader: string): Promise<Claimed | null> {
  const promise = transact('readwrite', ALL_STORES, async (tx): Promise<Claimed & { hidden: boolean }> => {
    const generation = readSignOutGeneration();
    const meta = await getMeta(tx);
    // What reads this document started before the claim noted.
    const from = readStoreEpoch();
    const unfinishedWipe = wipePending();
    if (!unfinishedWipe && meta && meta.reader === reader && meta.schema === STORE_SCHEMA && meta.signOutGeneration >= generation) {
      const hidden = meta.hiddenUntilVerified === true || isLocalStoreHidden(reader);
      if (meta.syncEnabled) setLocalStoreSyncEnabledMirror(reader);
      if (hidden) setLocalStoreHiddenMirror(reader);
      return { from, epoch: meta.epoch, hidden };
    }
    for (const store of ALL_STORES) tx.objectStore(store).clear();
    setLocalStoreHiddenMirror(null);
    setLocalStoreSyncEnabledMirror(null);
    const epoch = nextStoreEpoch(meta);
    putMeta(tx, { reader, epoch, signOutGeneration: generation, persisted: null });
    return { from, epoch, hidden: false };
  });
  // A wipe left unfinished is finished once this claim has emptied the store.
  void promise.then((claimed) => {
    if (claimed) settleWipePending(null);
  });
  claim = { reader, promise };
  void promise.then((claimed) => {
    if (claimed) void requestPersistence();
  });
  void promise.then((claimed) => {
    if (claimed && !claimed.hidden) void fillHot(reader);
  });
  return promise;
}

const claimFor = (reader: string): Promise<Claimed | null> =>
  claim && claim.reader === reader ? claim.promise : Promise.resolve(null);

/** The reader a wipe may keep the store for: the one this document names. The
 *  wipe keeps it only if the store is still theirs. */
const keepableReader = (): string | null => getLocalSnapshotPrincipal();

/** Empty the store and advance its epoch, voiding every read in flight in any
 *  tab. With ``keepReader`` it stays claimed for that reader (an authorization
 *  change, a quota failure), but only if it was theirs; otherwise it belongs to
 *  no one until a reader is named again. */
async function wipe(keepReader: string | null): Promise<void> {
  pendingReads.clear();
  dropPendingStreamRows();
  clearHot();
  seenHotEpoch = bumpLocalStoreHotEpoch();
  setLocalStoreHiddenMirror(null);
  setLocalStoreSyncEnabledMirror(null);
  const pending = markWipePending();
  // A wipe that runs out of space gives up rather than wiping again. It stays
  // pending, and the next claim finishes it.
  const wiped = await transact('readwrite', ALL_STORES, async (tx) => {
    const meta = await getMeta(tx);
    for (const store of ALL_STORES) tx.objectStore(store).clear();
    putMeta(tx, {
      reader: keepReader && meta?.reader === keepReader ? keepReader : null,
      epoch: nextStoreEpoch(meta),
      signOutGeneration: readSignOutGeneration(),
      persisted: null,
    });
    return true;
  }, { onQuota: 'none' });
  if (wiped) settleWipePending(pending);
}

/** Empty the store for good: the reader's session ended (it expired). It stays
 *  unclaimed until a reader is named again. */
export function wipeLocalStore(): Promise<void> {
  return wipe(null);
}

/** Wipe the store while preserving the current reader claim (used on 403/role
 *  change where the reader may still sign in or re-read under new rights). */
export function wipeLocalStoreForCurrentReader(): Promise<void> {
  return wipe(keepableReader());
}

/** Decision D7 (LSYNC-012): when a remote session expires (`login_required`),
 *  Phase 2 hides the store immediately and keeps it for the same reader until
 *  `POST /api/sync/visible` confirms access on sign-in (a different reader
 *  wipes it in `claimReader`). Works even on a cold reload before any principal
 *  is named by checking `meta.reader` / `meta.syncEnabled` directly. On Phase 1
 *  / older servers, wipes immediately. */
export async function hideLocalStoreForExpiry(): Promise<void> {
  const namedReader = getLocalSnapshotPrincipal();
  pendingReads.clear();
  dropPendingStreamRows();
  clearHot();
  seenHotEpoch = bumpLocalStoreHotEpoch();
  if (namedReader && isLocalStoreSyncEnabledMirrored(namedReader)) {
    setLocalStoreHiddenMirror(namedReader);
  }
  const hiddenReader = await transact('readwrite', [META], async (tx): Promise<string | null> => {
    const meta = await getMeta(tx);
    if (!meta || !meta.reader || meta.syncEnabled !== true) return null;
    if (namedReader && meta.reader !== namedReader) return null;
    const epoch = nextStoreEpoch(meta);
    putMeta(tx, { ...meta, epoch, hiddenUntilVerified: true });
    return meta.reader;
  }, { onQuota: 'none' });
  if (hiddenReader) {
    setLocalStoreHiddenMirror(hiddenReader);
    setLocalStoreSyncEnabledMirror(hiddenReader);
    return;
  }
  await wipe(null);
}

/** Hide the store for an active reader pending a Phase 2 visibility check (D8),
 *  advancing `meta.epoch` WITHOUT deleting rows so every in-flight page read or
 *  pre-change visibility check in any tab is fenced out before finalize. */
export async function hideLocalStoreForAuthCheck(reader: string | null = keepableReader()): Promise<boolean> {
  if (!reader) return false;
  pendingReads.clear();
  dropPendingStreamRows();
  clearHot();
  seenHotEpoch = bumpLocalStoreHotEpoch();
  setLocalStoreHiddenMirror(reader);
  const hidden = await transact('readwrite', [META], async (tx) => {
    const meta = await getMeta(tx);
    if (!meta || meta.reader !== reader || meta.syncEnabled !== true) return false;
    const epoch = nextStoreEpoch(meta);
    putMeta(tx, { ...meta, epoch, hiddenUntilVerified: true });
    return true;
  }, { onQuota: 'none' });
  return Boolean(hidden);
}

/** Clear the Phase 2 sync-enabled flag when a server reports 404 on sync
 *  endpoints so subsequent `authorization.changed` clears take the Phase 1
 *  wipe path instead of hiding behind an unsupported visibility check. */
export async function markLocalStoreSyncUnsupported(): Promise<void> {
  setLocalStoreSyncEnabledMirror(null);
  await transact('readwrite', [META], async (tx) => {
    const meta = await getMeta(tx);
    if (!meta || !meta.syncEnabled) return;
    putMeta(tx, { ...meta, syncEnabled: false, hiddenUntilVerified: false });
  }, { onQuota: 'none' });
}

subscribeLocalSnapshotPrincipal((next) => {
  claim = null;
  dropPendingStreamRows();
  clearHot();
  if (next) void claimReader(next);
});
if (getLocalSnapshotPrincipal()) void claimReader(getLocalSnapshotPrincipal()!);
// Every whole-store clear of the snapshots is a clear of this store too, awaited
// by whoever cleared, so sign-out does not navigate away before it lands. A
// sign-out or revocation unnames the reader first, so the store is left
// unclaimed; a quota clear always wipes to free space; an authorization change
// keeps the reader and (under Phase 2, D8) hides + advances epoch + runs a
// fresh visibility check instead of wiping all message history.
registerLocalSnapshotClearHook(async (reason) => {
  const reader = keepableReader();
  const hook = getLocalStoreAuthCheckHook();
  if (reason !== 'quota' && reader && hook && isLocalStoreSyncEnabledMirrored(reader)) {
    const hid = await hideLocalStoreForAuthCheck(reader);
    if (hid) {
      void hook().catch(() => undefined);
      return;
    }
  }
  await wipe(reader);
});
// A sign-out in another tab, including one running an older build that does not
// know this store exists, bumps the shared generation. Empty the store now
// rather than at the next open. Cross-tab hot invalidations drop only the
// affected rooms (or clear all on full hide/wipe).
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    if (event.key === SIGN_OUT_GENERATION_KEY) void wipe(null);
    if (event.key === STORE_HOT_EPOCH_KEY) syncHotInvalidations();
    if (event.key === STORE_HOT_DROP_KEY) syncHotInvalidations();
  });
  window.addEventListener('pagehide', () => {
    if (pendingStreamRows.size > 0) void flushStreamRows();
  });
}
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden' && pendingStreamRows.size > 0) void flushStreamRows();
  });
}

/** What the store looked like when a read started. Its answer may be written
 *  only while all of it still holds. */
export type LocalStoreTicket = {
  readonly sessionId: string;
  readonly reader: string | null;
  readonly storeEpoch: number;
  readonly observedAt: number;
  readonly streamToken: string;
};

/** Note the store's state as a read of ``sessionId`` starts. ``observedAt`` is
 *  when the request went out; a cached answer passes its original start. */
export function beginLocalStoreRead(sessionId: string, observedAt = Date.now()): LocalStoreTicket {
  pendingReads.set(sessionId, Math.max(pendingReads.get(sessionId) ?? 0, observedAt));
  return ticketFor(sessionId, observedAt);
}

function ticketFor(sessionId: string, observedAt: number): LocalStoreTicket {
  return {
    sessionId,
    reader: getLocalSnapshotPrincipal(),
    storeEpoch: readStoreEpoch(),
    observedAt,
    streamToken: currentStreamToken(),
  };
}

const readPending = (sessionId: string) =>
  Date.now() - (pendingReads.get(sessionId) ?? -Infinity) <= LOCAL_STORE_MAX_ANSWER_AGE_MS;

/** The reader a ticket's answer belongs to, or null when it may not be stored.
 *  A read that started before any reader was named belongs to the one named
 *  since. Wipes, sign-outs, and forgets in any tab are checked inside the
 *  transaction that writes it (``metaAdmits``, ``forgottenAt``). */
function ticketReader(ticket: LocalStoreTicket): string | null {
  const reader = ticket.reader ?? getLocalSnapshotPrincipal();
  if (!reader || reader !== getLocalSnapshotPrincipal()) return null;
  if (Date.now() - ticket.observedAt > LOCAL_STORE_MAX_ANSWER_AGE_MS) return null;
  return reader;
}

/** The reader and store epoch to write a ticket's answer under, once this
 *  document's claim for that reader has landed; null when it may not be
 *  written. Any wipe since the read started, in any tab, has moved the epoch. */
async function writerFor(ticket: LocalStoreTicket): Promise<{ reader: string; epoch: number } | null> {
  const reader = ticketReader(ticket);
  if (!reader) return null;
  const claimed = await claimFor(reader);
  if (!claimed || ticketReader(ticket) !== reader) return null;
  return { reader, epoch: ticket.storeEpoch === claimed.from ? claimed.epoch : ticket.storeEpoch };
}

// ---------------------------------------------------------------------------
// Rows

/** A row the server stored: a transcript Message, not a Delivery still being
 *  sent and not the projection of a claimed input. */
export const isStoredTranscriptRow = (row: WorkbenchMessage): boolean =>
  isTranscriptMessage(row)
  && !row.projection
  && row.state == null
  && (row as { delivery_id?: unknown }).delivery_id == null;

const isRow = (value: unknown): value is WorkbenchMessage =>
  typeof value === 'object' && value !== null
  && typeof (value as { id?: unknown }).id === 'string'
  && typeof (value as { type?: unknown }).type === 'string';

/** One transaction's row writes: each session's change in bytes, and the
 *  newest message each one gained, which is activity eviction ranks by. */
type RowWrite = { tx: IDBTransaction; sessionDelta: Map<string, number>; activeAt: Map<string, string> };

/** The later of two server timestamps; a missing or unreadable one loses. */
function laterTime(a: string, b: string | null | undefined): string {
  if (!b || Number.isNaN(Date.parse(b))) return a;
  if (!a || Number.isNaN(Date.parse(a))) return b;
  return Date.parse(b) > Date.parse(a) ? b : a;
}

type PutRowOutcome = { written: boolean; movedFrom?: string };

/** Apply ``row`` under P1 using preloaded ``existing`` and ``tombstone`` records. */
function applyPutRow(
  { tx, sessionDelta, activeAt }: RowWrite,
  row: WorkbenchMessage,
  sessionId: string,
  observedAt: number,
  watermarks: readonly Watermark[],
  existing: StoredMessage | undefined,
  tombstone: Tombstone | undefined,
): PutRowOutcome {
  if (existing && !shouldAcceptIncomingRevision(existing.row, row)) {
    return { written: false };
  }
  const existingRev = revisionOf(existing?.row);
  const incomingRev = revisionOf(row);
  const strictlyNewerRevision =
    existingRev !== null && incomingRev !== null && incomingRev > existingRev;
  if (
    (!strictlyNewerRevision && existing && existing.observedAt > observedAt) ||
    (tombstone && tombstone.observedAt > observedAt)
  ) {
    return { written: false };
  }
  // A newer page of this session that proved this stretch without the row keeps
  // it out. Neither an older tombstone nor an older copy says so: a page that
  // finds the row already gone (removed, or stored under another session it moved
  // to) removes nothing here, so it leaves nothing newer of its own.
  const key = orderKeyOf(row);
  if (
    !strictlyNewerRevision &&
    watermarks.some((mark) => mark.observedAt > observedAt && withinReach(key, mark.low, mark.high))
  ) {
    return { written: false };
  }
  const stored: StoredMessage = {
    id: row.id,
    sessionId,
    orderAt: key.at,
    row,
    observedAt,
    bytes: byteSize(row),
  };
  tx.objectStore(MESSAGES).put(stored);
  if (tombstone) tx.objectStore(TOMBSTONES).delete(row.id);
  if (existing) sessionDelta.set(existing.sessionId, (sessionDelta.get(existing.sessionId) ?? 0) - existing.bytes);
  sessionDelta.set(sessionId, (sessionDelta.get(sessionId) ?? 0) + stored.bytes);
  activeAt.set(sessionId, laterTime(activeAt.get(sessionId) ?? '', row.delivered_at || row.created_at));
  return {
    written: true,
    ...(existing && existing.sessionId !== sessionId ? { movedFrom: existing.sessionId } : {}),
  };
}

function sessionKeyRange(sessionId: string, low: OrderKey | null, high: OrderKey | null): IDBKeyRange {
  // Arrays sort after strings in IndexedDB key order, so ``[sessionId]`` is below
  // and ``[sessionId, []]`` above every ``[sessionId, orderAt, id]``.
  const lower = low ? [sessionId, low.at, low.id] : [sessionId];
  const upper = high ? [sessionId, high.at, high.id] : [sessionId, []];
  return IDBKeyRange.bound(lower, upper);
}

/** Keep each session's byte count in step with its rows, so eviction sees
 *  every row, including rows of a session no session read has named yet; and
 *  its activity, so a conversation whose messages keep arriving on the stream
 *  ranks as active without another session read. Returns whether each touched
 *  session holds both a session row and bootstrap chrome. */
async function applySessionDelta(
  tx: IDBTransaction,
  { sessionDelta, activeAt }: RowWrite,
  touchedAt: number,
): Promise<Map<string, boolean>> {
  const sessions = tx.objectStore(SESSIONS);
  const touched = [...new Set([...sessionDelta.keys(), ...activeAt.keys()])];
  const existing = await Promise.all(
    touched.map((sessionId) => settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>)),
  );
  const hasChrome = new Map<string, boolean>();
  for (let i = 0; i < touched.length; i += 1) {
    const sessionId = touched[i]!;
    const stored = existing[i]
      ?? { id: sessionId, row: null, observedAt: 0, touchedAt, lastActiveAt: '', bytes: 0 };
    hasChrome.set(sessionId, Boolean(stored.row && stored.chrome));
    const rowActivity = activeAt.get(sessionId);
    const nextTranscriptAt = rowActivity
      ? laterTime(stored.transcriptActiveAt ?? '', rowActivity)
      : stored.transcriptActiveAt;
    sessions.put({
      ...stored,
      bytes: Math.max(0, stored.bytes + (sessionDelta.get(sessionId) ?? 0)),
      touchedAt: Math.max(stored.touchedAt, touchedAt),
      lastActiveAt: laterTime(stored.lastActiveAt, rowActivity),
      ...(nextTranscriptAt !== undefined ? { transcriptActiveAt: nextTranscriptAt } : {}),
    } satisfies StoredSession);
  }
  return hasChrome;
}

// ---------------------------------------------------------------------------
// Pages

export type LocalStorePageRequest = { kind: 'tail' } | { kind: 'before' } | { kind: 'around' };

export type LocalStorePageAnswer = {
  messages?: WorkbenchMessage[] | null;
  next_before_id?: string | null;
  next_after_id?: string | null;
  anchor_id?: string | null;
  /** ``messages`` leaves out what this chat does not draw. */
  details_hidden?: boolean;
  /** Opaque sealed cursor stamped when the read ran (Phase 2). */
  sync_cursor?: string | null;
  /** Server change-log incarnation when the read ran (Phase 2). */
  incarnation?: string | null;
  /** Authoritative reader identity for the response (Phase 2, LSYNC-009). */
  reader?: string | null;
  /** Reader's instance role when stamped on bootstrap/messages (Phase 2). */
  instance_role?: string | null;
  /** Reader's access digest when stamped on bootstrap/messages (Phase 2). */
  access_digest?: string | null;
};

/** What ``answer`` proves, or null when it proves nothing it may be applied
 *  for: an ``around`` window whose anchor the server could not resolve, or an
 *  empty page that does not reach both ends. */
function reachOf(request: LocalStorePageRequest, answer: LocalStorePageAnswer, rows: WorkbenchMessage[]): PageReach | null {
  if (request.kind === 'around' && !answer.anchor_id) return null;
  const keys = rows.map(orderKeyOf).sort(compareKeys);
  const first = keys[0] ?? null;
  const last = keys[keys.length - 1] ?? null;
  const startReached = answer.next_before_id == null;
  const tail = request.kind === 'tail' || (request.kind === 'around' && answer.next_after_id == null);
  if (!first && !(startReached && tail)) return null;
  return { low: startReached ? null : first, high: tail ? null : last, first, last };
}

/** Write a server page for ``ticket``'s session under P1 and P2. */
export async function recordLocalStorePage(
  ticket: LocalStoreTicket,
  request: LocalStorePageRequest,
  answer: LocalStorePageAnswer,
  session?: WorkbenchSession | null,
  chrome?: LocalStoreChatChrome,
): Promise<void> {
  if (session?.status === 'archived') {
    await forgetLocalStoreSession(ticket.sessionId, { ifNotNewerThan: ticket.observedAt });
    return;
  }
  // Only rows the server stored decide the reach. A claimed-input projection is
  // appended to a tail whatever its age, so its key says nothing about which
  // stretch of history the page covers.
  const stored = (Array.isArray(answer.messages) ? answer.messages.filter(isRow) : [])
    .filter((row) => row.session_id === ticket.sessionId && isStoredTranscriptRow(row));
  const reach = reachOf(request, answer, stored);
  if (!reach && !session) return;
  const writer = await writerFor(ticket);
  if (!writer) return;
  // LSYNC-009: refuse a response naming another reader.
  if (typeof answer.reader === 'string' && answer.reader && answer.reader !== writer.reader) return;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const { sessionId, observedAt } = ticket;
  const now = Date.now();
  let roleChangedWipe = false;
  let digestChanged = false;
  await transact('readwrite', ALL_STORES, async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    let meta = (await getMeta(tx))!;
    if (instanceRoleChanged(meta.instanceRole, answer.instance_role)) {
      roleChangedWipe = true;
      return;
    }
    if (meta.accessDigest && answer.access_digest && meta.accessDigest !== answer.access_digest) {
      digestChanged = true;
    }
    // LSYNC-015: if the server incarnation rotated (backup restore / table recreate),
    // invalidate all existing cursors and mark all ranges unverified before applying.
    const incomingIncarnation = typeof answer.incarnation === 'string' && answer.incarnation ? answer.incarnation : null;
    if (incomingIncarnation && meta.incarnation && meta.incarnation !== incomingIncarnation) {
      await resetAllCursorsAndRanges(tx, meta, incomingIncarnation);
      meta = { ...meta, incarnation: incomingIncarnation };
    }
    const nextMeta: Meta = {
      ...meta,
      ...(incomingIncarnation && !meta.incarnation ? { incarnation: incomingIncarnation } : {}),
      ...(meta.instanceRole == null && answer.instance_role != null ? { instanceRole: answer.instance_role } : {}),
      ...(meta.accessDigest == null && answer.access_digest != null ? { accessDigest: answer.access_digest } : {}),
    };
    if (
      nextMeta.incarnation !== meta.incarnation
      || nextMeta.instanceRole !== meta.instanceRole
      || nextMeta.accessDigest !== meta.accessDigest
    ) {
      putMeta(tx, nextMeta);
    }
    const rangesStore = tx.objectStore(RANGES);
    const current = await settle(rangesStore.get(sessionId) as IDBRequest<StoredRanges | undefined>);
    // Forgotten or policy-purged (role / details_hidden change), in this tab or
    // another, after this answer was read.
    if (current?.forgottenAt != null && current.forgottenAt >= observedAt) return;
    if (current?.purgedAt != null && current.purgedAt >= observedAt) return;
    const sessions = tx.objectStore(SESSIONS);
    const held = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
    const incomingCursor = typeof answer.sync_cursor === 'string' && answer.sync_cursor ? answer.sync_cursor : null;
    const adoptedFirstCursor = Boolean(incomingCursor && !held?.syncCursor);
    const isTailPage = reach?.high === null;
    const nextCursorAtTail = adoptedFirstCursor
      ? isTailPage
      : (isTailPage && held?.syncCursor ? true : undefined);
    const pageStreamToken = currentStreamToken();
    const pageTailClaim = streamLive && ticket.streamToken === pageStreamToken;
    const nextSyncedToken = adoptedFirstCursor && isTailPage && pageTailClaim ? pageStreamToken : undefined;
    const pageDetailsHidden = answer.details_hidden ?? chrome?.details_hidden;
    if (session && session.id === sessionId) {
      const tailTranscriptAt = isTailPage
        ? laterTime(reach.last?.at ?? '', session.last_active_at || session.updated_at || '')
        : undefined;
      await putSession(
        tx,
        session,
        observedAt,
        now,
        chrome,
        tailTranscriptAt,
        adoptedFirstCursor ? incomingCursor : undefined,
        pageDetailsHidden !== undefined && held?.detailsHidden === undefined
          ? { detailsHidden: pageDetailsHidden }
          : undefined,
        nextSyncedToken,
        nextCursorAtTail,
      );
    } else if (held && (adoptedFirstCursor || nextCursorAtTail !== undefined)) {
      sessions.put({
        ...held,
        ...(adoptedFirstCursor ? { syncCursor: incomingCursor } : {}),
        ...(nextCursorAtTail !== undefined ? { cursorAtTail: nextCursorAtTail } : {}),
        ...(nextSyncedToken !== undefined ? { syncedStreamToken: nextSyncedToken } : {}),
        ...(pageDetailsHidden !== undefined && held.detailsHidden === undefined ? { detailsHidden: pageDetailsHidden } : {}),
      } satisfies StoredSession);
    }
    // "Hide details" was turned between this answer and the last one kept: the newer of the two says how the chat is
    // drawn, and what the older one covered was counted the other way.
    const heldHidden = held?.chrome && Boolean(held.chrome.details_hidden);
    const heldAt = held?.detailsObservedAt ?? held?.chromeObservedAt ?? Number.NEGATIVE_INFINITY;
    const late = heldHidden !== undefined && heldAt > observedAt;
    const turned = heldHidden !== undefined && answer.details_hidden !== undefined && heldHidden !== answer.details_hidden;
    if (answer.details_hidden !== undefined) {
      const kept = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
      if (kept?.chrome) {
        sessions.put({
          ...kept, chrome: { ...kept.chrome, details_hidden: late ? heldHidden : answer.details_hidden },
          detailsObservedAt: late ? heldAt : observedAt,
        } satisfies StoredSession);
      }
    }
    if (turned && late) return;
    if (!reach) return;
    const write: RowWrite = { tx, sessionDelta: new Map(), activeAt: new Map() };
    const uniqueStored = new Map<string, WorkbenchMessage>();
    for (const row of stored) uniqueStored.set(row.id, row);
    const messages = tx.objectStore(MESSAGES);
    const tombstones = tx.objectStore(TOMBSTONES);
    const [inReach, tombstoneCount] = await Promise.all([
      settle(messages.index(BY_SESSION).getAll(sessionKeyRange(sessionId, reach.low, reach.high)) as IDBRequest<StoredMessage[]>),
      settle(tombstones.count()),
    ]);
    const hasTombstones = tombstoneCount > 0;
    const inReachById = new Map<string, StoredMessage>();
    // Rows newer than the page (P1) survive it. Those above a tail's last row
    // arrived on the stream while it was out; when that stream stayed continuous
    // since the request started, the tail's coverage reaches over them.
    let streamedAbove: OrderKey | null = null;
    for (const row of inReach) {
      if (uniqueStored.has(row.id)) {
        inReachById.set(row.id, row);
        continue;
      }
      if (row.observedAt > observedAt) {
        const key = orderKeyOf(row.row);
        if (reach.high === null && (!reach.last || compareKeys(key, reach.last) > 0)
          && (!streamedAbove || compareKeys(key, streamedAbove) > 0)) streamedAbove = key;
        continue;
      }
      messages.delete(row.id);
      tombstones.put({ id: row.id, sessionId, observedAt } satisfies Tombstone);
      write.sessionDelta.set(sessionId, (write.sessionDelta.get(sessionId) ?? 0) - row.bytes);
    }
    const watermarks = (current?.watermarks ?? []).filter((mark) => now - mark.observedAt <= LOCAL_STORE_MAX_ANSWER_AGE_MS);
    const rowsToPut = [...uniqueStored.values()];
    const preloaded = await Promise.all(rowsToPut.map(async (row) => {
      const existingPromise = inReachById.has(row.id)
        ? Promise.resolve(inReachById.get(row.id))
        : settle(messages.get(row.id) as IDBRequest<StoredMessage | undefined>);
      const tombstonePromise = hasTombstones
        ? settle(tombstones.get(row.id) as IDBRequest<Tombstone | undefined>)
        : Promise.resolve(undefined);
      const [existing, tombstone] = await Promise.all([existingPromise, tombstonePromise]);
      return { row, existing, tombstone };
    }));
    for (const { row, existing, tombstone } of preloaded) {
      applyPutRow(write, row, sessionId, observedAt, watermarks, existing, tombstone);
    }
    // A tail read across a stream gap, or while the stream is down, cannot
    // account for what the stream did not deliver, so its coverage gets no tail
    // claim and nothing streamed extends it.
    const streamToken = currentStreamToken();
    const tailClaim = streamLive && ticket.streamToken === streamToken;
    // A forget emptied the ranges, so what is here was written since.
    // Where details show again, no stretch read without them is held in full.
    // LSYNC-016: when this page establishes the session's first sync cursor,
    // mark pre-existing ranges outside this page's reach unverified.
    let ranges = mergePageCoverage(
      turned && !answer.details_hidden ? [] : current?.ranges ?? [],
      reach,
      { streamToken, now, tailClaim, markExistingUnverified: adoptedFirstCursor },
    );
    if (streamedAbove && tailClaim) ranges = extendTailCoverage(ranges, streamedAbove, streamToken);
    // Preserve tailGap if this tail response could not cover newer retained rows
    // above it (streamedAbove without a continuous tailClaim), or on non-tail pages.
    const hasUncoveredAbove = Boolean(streamedAbove && !tailClaim);
    const nextTailGap = hasUncoveredAbove
      ? true
      : reach.high === null
        ? false
        : Boolean(current?.tailGap);
    rangesStore.put({
      sessionId,
      ranges,
      watermarks: [...watermarks, { low: reach.low, high: reach.high, observedAt }],
      ...(nextTailGap ? { tailGap: true } : {}),
      // Kept: an answer read before the forget or purge may still be on its way.
      ...(current?.forgottenAt != null ? { forgottenAt: current.forgottenAt } : {}),
      ...(current?.purgedAt != null ? { purgedAt: current.purgedAt } : {}),
    } satisfies StoredRanges);
    await applySessionDelta(tx, write, now);
  });
  if (roleChangedWipe) {
    await wipe(writer.reader);
    return;
  }
  refreshHot(sessionId);
  scheduleBudgetCheck();
  if (digestChanged) {
    const hook = getLocalStoreAuthCheckHook();
    if (hook) {
      void hideLocalStoreForAuthCheck(writer.reader).then((hidden) => {
        if (hidden) void hook();
      });
    }
  }
}

async function putSession(
  tx: IDBTransaction,
  session: WorkbenchSession,
  observedAt: number,
  now: number,
  chrome?: LocalStoreChatChrome,
  transcriptAt?: string,
  syncCursor?: string | null,
  policy?: { roomRole?: string | null; detailsHidden?: boolean },
  syncedStreamToken?: string | null,
  cursorAtTail?: boolean,
): Promise<void> {
  const sessions = tx.objectStore(SESSIONS);
  const existing = await settle(sessions.get(session.id) as IDBRequest<StoredSession | undefined>);
  // The row and the chrome each take the newest answer for themselves (P1).
  // Respect `patchedAt` so an older in-flight read cannot overwrite a newer
  // local title/pin/route patch, while still advancing authoritative `observedAt`.
  const rowFresh = !existing || Math.max(existing.observedAt, existing.patchedAt ?? 0) <= observedAt;
  const authoritativeFresh = !existing || existing.observedAt < observedAt;
  const chromeFresh = chrome !== undefined && (existing?.chromeObservedAt ?? Number.NEGATIVE_INFINITY) <= observedAt;
  const nextTranscriptAt = transcriptAt !== undefined
    ? laterTime(existing?.transcriptActiveAt ?? '', transcriptAt)
    : existing?.transcriptActiveAt;
  const transcriptFresh = nextTranscriptAt !== existing?.transcriptActiveAt;
  const nextSyncCursor = syncCursor !== undefined ? syncCursor : existing?.syncCursor;
  const nextCursorAtTail = cursorAtTail !== undefined ? cursorAtTail : existing?.cursorAtTail;
  const nextSyncedToken = syncedStreamToken !== undefined ? syncedStreamToken : existing?.syncedStreamToken;
  const nextRoomRole = policy && 'roomRole' in policy ? policy.roomRole : existing?.roomRole;
  const nextDetailsHidden = policy && 'detailsHidden' in policy ? policy.detailsHidden : existing?.detailsHidden;
  const metaFresh = nextSyncCursor !== existing?.syncCursor
    || nextCursorAtTail !== existing?.cursorAtTail
    || nextSyncedToken !== existing?.syncedStreamToken
    || nextRoomRole !== existing?.roomRole
    || nextDetailsHidden !== existing?.detailsHidden;
  if (!rowFresh && !authoritativeFresh && !chromeFresh && !transcriptFresh && !metaFresh) return;
  const row: StoredSession = rowFresh
    ? {
      id: session.id,
      row: session,
      observedAt: Math.max(existing?.observedAt ?? observedAt, observedAt),
      ...(existing?.patchedAt !== undefined && existing.patchedAt > observedAt ? { patchedAt: existing.patchedAt } : {}),
      touchedAt: Math.max(existing?.touchedAt ?? 0, now),
      // Messages stored since may be newer than the session row says.
      lastActiveAt: laterTime(existing?.lastActiveAt ?? '', session.last_active_at || session.updated_at),
      ...(nextTranscriptAt !== undefined ? { transcriptActiveAt: nextTranscriptAt } : {}),
      bytes: existing?.bytes ?? 0,
      ...(existing?.media ? { media: existing.media } : {}),
      ...(existing?.detailsObservedAt !== undefined ? { detailsObservedAt: existing.detailsObservedAt } : {}),
      ...(nextSyncCursor !== undefined ? { syncCursor: nextSyncCursor } : {}),
      ...(nextCursorAtTail !== undefined ? { cursorAtTail: nextCursorAtTail } : {}),
      ...(nextSyncedToken !== undefined ? { syncedStreamToken: nextSyncedToken } : {}),
      ...(nextRoomRole !== undefined ? { roomRole: nextRoomRole } : {}),
      ...(nextDetailsHidden !== undefined ? { detailsHidden: nextDetailsHidden } : {}),
    }
    : {
      ...existing!,
      observedAt: Math.max(existing!.observedAt, observedAt),
      ...(nextTranscriptAt !== undefined ? { transcriptActiveAt: nextTranscriptAt } : {}),
      ...(nextSyncCursor !== undefined ? { syncCursor: nextSyncCursor } : {}),
      ...(nextCursorAtTail !== undefined ? { cursorAtTail: nextCursorAtTail } : {}),
      ...(nextSyncedToken !== undefined ? { syncedStreamToken: nextSyncedToken } : {}),
      ...(nextRoomRole !== undefined ? { roomRole: nextRoomRole } : {}),
      ...(nextDetailsHidden !== undefined ? { detailsHidden: nextDetailsHidden } : {}),
      chrome: undefined,
      chromeObservedAt: undefined,
    };
  sessions.put({
    ...row,
    // A session read that is not a bootstrap keeps what the last one said.
    ...(chromeFresh
      ? { chrome, chromeObservedAt: observedAt }
      : existing?.chrome ? { chrome: existing.chrome, chromeObservedAt: existing.chromeObservedAt } : {}),
  } satisfies StoredSession);
}

/** Store a session row the client received on its own (a session read). */
export async function recordLocalStoreSession(ticket: LocalStoreTicket, session: WorkbenchSession | null | undefined): Promise<void> {
  if (!session || session.id !== ticket.sessionId) return;
  if (session.status === 'archived') {
    await forgetLocalStoreSession(session.id, { ifNotNewerThan: ticket.observedAt });
    return;
  }
  const writer = await writerFor(ticket);
  if (!writer) return;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const now = Date.now();
  await transact('readwrite', [META, SESSIONS, RANGES], async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    const marker = await settle(tx.objectStore(RANGES).get(session.id) as IDBRequest<StoredRanges | undefined>);
    if (marker?.forgottenAt != null && marker.forgottenAt >= ticket.observedAt) return;
    await putSession(tx, session, ticket.observedAt, now);
  });
  refreshHot(session.id);
}

// ---------------------------------------------------------------------------
// Attachments

/** What an attachment's card shows (``/api/media/<token>/meta``): its name,
 *  type, and size. Never the file itself (decision D1). */
export type LocalStoreMediaMeta = { name?: string; ext?: string; content_type?: string; size: number | null };

/** Attachments kept per session; the least recently stored go first. Each is a
 *  few hundred bytes and leaves with its session, so none counts against the
 *  budget. */
const MEDIA_PER_SESSION = 200;

function mediaMetaOf(value: unknown): LocalStoreMediaMeta | null {
  if (typeof value !== 'object' || value === null) return null;
  const fields = value as Record<string, unknown>;
  const meta: LocalStoreMediaMeta = { size: typeof fields.size === 'number' && Number.isFinite(fields.size) ? fields.size : null };
  for (const key of ['name', 'ext', 'content_type'] as const) {
    if (typeof fields[key] === 'string') meta[key] = fields[key].slice(0, 512);
  }
  return meta;
}

/** Keep the metadata of an attachment shown in ``ticket``'s session, so its
 *  card shows offline. Only for a session the store
 *  keeps, and not when the session was forgotten or evicted after the request
 *  went out. */
export async function recordLocalStoreMediaMeta(ticket: LocalStoreTicket, url: string, value: unknown): Promise<void> {
  const meta = mediaMetaOf(value);
  if (!meta) return;
  const writer = await writerFor(ticket);
  if (!writer) return;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  await transact('readwrite', [META, SESSIONS, RANGES], async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    const record = await settle(tx.objectStore(RANGES).get(ticket.sessionId) as IDBRequest<StoredRanges | undefined>);
    if (record?.forgottenAt != null && record.forgottenAt >= ticket.observedAt) return;
    // Kept: it has coverage. A forget or an eviction empties the ranges.
    if (!record || record.ranges.length === 0) return;
    const sessions = tx.objectStore(SESSIONS);
    const stored = await settle(sessions.get(ticket.sessionId) as IDBRequest<StoredSession | undefined>);
    if (!stored) return;
    const media = { ...stored.media };
    delete media[url];
    media[url] = meta;
    const urls = Object.keys(media);
    for (const old of urls.slice(0, Math.max(0, urls.length - MEDIA_PER_SESSION))) delete media[old];
    sessions.put({ ...stored, media } satisfies StoredSession);
  });
}

/** What the diagnostics page shows of the store: whether the browser granted
 *  persistent storage when it was asked (null when it was not asked, as in a
 *  plain browser tab, decision D5), and the bytes the store holds. */
export type LocalStoreDiagnostics = { persisted: boolean | null; bytes: number };

export function readLocalStoreDiagnostics(): Promise<LocalStoreDiagnostics | null> {
  return readAsReader([SESSIONS], async (tx, meta) => {
    const sessions = await settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>);
    return { persisted: meta.persisted, bytes: sessions.reduce((sum, session) => sum + session.bytes, 0) };
  });
}

/** The stored metadata of an attachment shown in ``sessionId``, or null. */
export function readLocalStoreMediaMeta(sessionId: string, url: string): Promise<LocalStoreMediaMeta | null> {
  return readAsReader([SESSIONS], async (tx) => {
    const stored = await settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>);
    return stored?.media?.[url] ?? null;
  });
}

// ---------------------------------------------------------------------------
// The event stream

/** Window for coalescing rapid ``message.new`` / ``message.updated`` writes
 *  into a single batched IndexedDB transaction while deduplicating repeated
 *  updates for the same row id. Explicit reads/writes/forgets flush at once. */
const STREAM_FLUSH_DELAY_MS = 50;

type PendingStreamRow = {
  row: WorkbenchMessage;
  sessionId: string;
  ticket: LocalStoreTicket;
  streamToken: string;
  streamLiveAtArrival: boolean;
  waiters: Array<() => void>;
};

const pendingStreamRows = new Map<string, PendingStreamRow>();
let streamFlushTimer: ReturnType<typeof setTimeout> | null = null;
let inFlightStreamFlush: Promise<void> | null = null;
let streamEnqueueSeq = 0;
let streamFlushedSeq = 0;

function dropPendingStreamRows(): void {
  if (streamFlushTimer !== null) {
    clearTimeout(streamFlushTimer);
    streamFlushTimer = null;
  }
  streamFlushedSeq = Math.max(streamFlushedSeq, streamEnqueueSeq);
  if (pendingStreamRows.size === 0) return;
  const dropped = [...pendingStreamRows.values()];
  pendingStreamRows.clear();
  for (const item of dropped) {
    for (const resolve of item.waiters) resolve();
  }
}

function scheduleStreamFlush(): void {
  if (streamFlushTimer !== null) return;
  streamFlushTimer = setTimeout(() => {
    streamFlushTimer = null;
    void flushStreamRows();
  }, STREAM_FLUSH_DELAY_MS);
}

/** Flush stream row writes queued up to this moment (bounded to a finite
 *  sequence boundary so continuous arrivals in other sessions cannot starve
 *  reads, page writes, or forgets). Subsequent arrivals wait for the next
 *  scheduled batch. */
async function flushStreamRows(): Promise<void> {
  const targetSeq = streamEnqueueSeq;
  if (streamFlushedSeq >= targetSeq && !inFlightStreamFlush) return;
  if (streamFlushTimer !== null) {
    clearTimeout(streamFlushTimer);
    streamFlushTimer = null;
  }
  while (streamFlushedSeq < targetSeq) {
    if (inFlightStreamFlush) {
      await inFlightStreamFlush;
      continue;
    }
    const batchSeq = streamEnqueueSeq;
    const batch = [...pendingStreamRows.values()];
    pendingStreamRows.clear();
    if (batch.length === 0) {
      streamFlushedSeq = Math.max(streamFlushedSeq, batchSeq);
      break;
    }
    const run = commitStreamBatch(batch).finally(() => {
      streamFlushedSeq = Math.max(streamFlushedSeq, batchSeq);
      if (inFlightStreamFlush === run) inFlightStreamFlush = null;
      for (const item of batch) {
        for (const resolve of item.waiters) resolve();
      }
      if (pendingStreamRows.size > 0) scheduleStreamFlush();
    });
    inFlightStreamFlush = run;
    await run;
  }
}

/** A row from ``message.new`` or ``message.updated``. Stored only for sessions
 *  the store already holds or this document is reading; it extends the tail
 *  range when the stream that carried it has been continuous since that range
 *  was verified. Rapid arrivals are coalesced into one transaction. */
export function recordLocalStoreStreamRow(row: WorkbenchMessage | null | undefined): Promise<void> {
  if (!row?.session_id || typeof row.id !== 'string') return Promise.resolve();
  if (!row.removed && (!isRow(row) || !isStoredTranscriptRow(row))) return Promise.resolve();
  const sessionId = row.session_id;
  // Not a read: an arriving row does not make its own session one worth keeping.
  const ticket = ticketFor(sessionId, Date.now());
  const streamToken = currentStreamToken();
  const streamLiveAtArrival = streamLive;
  return new Promise<void>((resolve) => {
    streamEnqueueSeq += 1;
    const existing = pendingStreamRows.get(row.id);
    if (existing) {
      if (
        !existing.row.removed &&
        (row.removed || shouldAcceptIncomingRevision(existing.row, row)) &&
        ticket.observedAt >= existing.ticket.observedAt
      ) {
        existing.row = row;
        existing.sessionId = sessionId;
        existing.ticket = ticket;
        existing.streamToken = streamToken;
        existing.streamLiveAtArrival = streamLiveAtArrival;
      }
      existing.waiters.push(resolve);
    } else {
      pendingStreamRows.set(row.id, { row, sessionId, ticket, streamToken, streamLiveAtArrival, waiters: [resolve] });
    }
    scheduleStreamFlush();
  });
}

async function commitStreamBatch(batch: readonly PendingStreamRow[]): Promise<void> {
  const writers = await Promise.all(batch.map((item) => writerFor(item.ticket)));
  type Group = { reader: string; epoch: number; items: PendingStreamRow[] };
  const groups = new Map<string, Group>();
  for (let i = 0; i < batch.length; i += 1) {
    const writer = writers[i];
    if (!writer) continue;
    const key = `${writer.reader}\n${writer.epoch}`;
    let group = groups.get(key);
    if (!group) {
      group = { reader: writer.reader, epoch: writer.epoch, items: [] };
      groups.set(key, group);
    }
    group.items.push(batch[i]!);
  }
  let wroteAny = false;
  for (const { reader, epoch, items } of groups.values()) {
    const sessionIds = [...new Set(items.map((item) => item.sessionId))];
    const generation = hotGeneration;
    const dropsAtStart = new Map(sessionIds.map((id) => [id, hotDrops.get(id) ?? 0]));
    const now = Date.now();
    const committed = await transact('readwrite', [META, SESSIONS, MESSAGES, RANGES, TOMBSTONES], async (tx) => {
      if (!(await metaAdmits(tx, reader, epoch))) return null;
      const rangesStore = tx.objectStore(RANGES);
      const messages = tx.objectStore(MESSAGES);
      const tombstones = tx.objectStore(TOMBSTONES);
      const [rangeRecords, existingRows, tombstoneCount] = await Promise.all([
        Promise.all(sessionIds.map((id) => settle(rangesStore.get(id) as IDBRequest<StoredRanges | undefined>))),
        Promise.all(items.map((item) => settle(messages.get(item.row.id) as IDBRequest<StoredMessage | undefined>))),
        settle(tombstones.count()),
      ]);
      const tombstoneRecords = tombstoneCount > 0
        ? await Promise.all(items.map((item) => settle(tombstones.get(item.row.id) as IDBRequest<Tombstone | undefined>)))
        : items.map(() => undefined);
      const rangesBySession = new Map<string, StoredRanges | undefined>(
        sessionIds.map((id, i) => [id, rangeRecords[i]]),
      );
      const dirtyRanges = new Set<string>();
      const write: RowWrite = { tx, sessionDelta: new Map(), activeAt: new Map() };
      const writtenBySession = new Map<string, WorkbenchMessage[]>();
      const movedOutSessions = new Set<string>();
      const removedBySession = new Map<string, string[]>();

      for (let i = 0; i < items.length; i += 1) {
        const item = items[i]!;
        const { row, sessionId, ticket, streamToken } = item;
        const record = rangesBySession.get(sessionId);
        const forgottenAt = record?.forgottenAt;
        const purgedAt = record?.purgedAt;
        // A row that arrived before the session's forget or policy purge never lands.
        if (forgottenAt != null && ticket.observedAt <= forgottenAt) continue;
        if (purgedAt != null && ticket.observedAt <= purgedAt) continue;
        // Kept: it has coverage. A forget or an eviction empties the ranges.
        const current = record && record.ranges.length > 0 ? record : undefined;
        // A pending read admits the session's rows only if it came after any forget
        // or purge of it in any tab.
        const admitted = readPending(sessionId)
          && (forgottenAt == null || (pendingReads.get(sessionId) ?? 0) > forgottenAt)
          && (purgedAt == null || (pendingReads.get(sessionId) ?? 0) > purgedAt);
        const existing = existingRows[i];
        // Taken away for good, whatever copy is held; an older answer cannot bring it back.
        if (row.removed) {
          messages.delete(row.id);
          tombstones.put({ id: row.id, sessionId, observedAt: ticket.observedAt } satisfies Tombstone);
          if (existing) {
            write.sessionDelta.set(existing.sessionId, (write.sessionDelta.get(existing.sessionId) ?? 0) - existing.bytes);
            removedBySession.set(existing.sessionId, [...(removedBySession.get(existing.sessionId) ?? []), row.id]);
          }
          continue;
        }
        if (!current && !admitted) {
          // A session the store does not keep. The row may still have moved here
          // from one it keeps (``promote_suppressed_native_message`` rebinds rows):
          // the old copy leaves that session under the same P1 ordering.
          const movedFrom = applyRemoveMovedRow(write, row, sessionId, ticket.observedAt, existing);
          if (movedFrom) movedOutSessions.add(movedFrom);
          continue;
        }
        // A newer page of the session that left the row out wins over its arrival.
        const outcome = applyPutRow(
          write, row, sessionId, ticket.observedAt, record?.watermarks ?? [], existing, tombstoneRecords[i],
        );
        if (!outcome.written) continue;
        if (outcome.movedFrom) movedOutSessions.add(outcome.movedFrom);
        if (current) {
          const rowKey = orderKeyOf(row);
          const nextRanges = item.streamLiveAtArrival
            ? extendTailCoverage(current.ranges, rowKey, streamToken)
            : current.ranges;
          const covered = isCovered(nextRanges, rowKey, streamToken);
          const nextTailGap = !covered ? true : current.tailGap;
          if (nextRanges !== current.ranges || nextTailGap !== current.tailGap) {
            rangesBySession.set(sessionId, {
              ...current,
              ranges: nextRanges,
              ...(nextTailGap ? { tailGap: true } : {}),
            });
            dirtyRanges.add(sessionId);
          }
        }
        let rows = writtenBySession.get(sessionId);
        if (!rows) {
          rows = [];
          writtenBySession.set(sessionId, rows);
        }
        rows.push(row);
      }

      for (const sessionId of dirtyRanges) {
        const updated = rangesBySession.get(sessionId);
        if (updated) rangesStore.put(updated);
      }
      const sessionHasChrome = await applySessionDelta(tx, write, now);
      const finalRangesBySession = new Map<string, CoverageRange[]>();
      for (const sessionId of writtenBySession.keys()) {
        finalRangesBySession.set(sessionId, rangesBySession.get(sessionId)?.ranges ?? []);
      }
      return { writtenBySession, finalRangesBySession, movedOutSessions, removedBySession, sessionHasChrome };
    });

    if (!committed) continue;
    if (committed.writtenBySession.size > 0 || committed.movedOutSessions.size > 0 || committed.removedBySession.size > 0) wroteAny = true;
    if (generation === hotGeneration && getLocalSnapshotPrincipal() === reader) {
      for (const [removedFrom, gone] of committed.removedBySession) {
        // Out of memory at once, and out of a read that began before this: it finds a newer patch.
        hotPatches.set(removedFrom, (hotPatches.get(removedFrom) ?? 0) + 1);
        const held = hot.get(removedFrom);
        if (!held) continue;
        hot.set(removedFrom, { ...held, messages: held.messages.filter((message) => !gone.includes(message.id)) });
        refreshHot(removedFrom);
      }
      for (const movedSessionId of committed.movedOutSessions) {
        if (hot.has(movedSessionId)) refreshHot(movedSessionId);
      }
      for (const [sessionId, rows] of committed.writtenBySession) {
        if ((hotDrops.get(sessionId) ?? 0) !== (dropsAtStart.get(sessionId) ?? 0)) continue;
        const finalRanges = committed.finalRangesBySession.get(sessionId) ?? [];
        if (
          committed.movedOutSessions.has(sessionId)
          || hotDirty.has(sessionId)
          || hotReloadPending.has(sessionId)
          || (inFlightFullHotLoads.get(sessionId) ?? 0) > 0
        ) {
          // A page/session write, moved-row removal, or non-backfill reload is
          // already pending for this session; reload from disk instead of
          // patching a potentially stale RAM entry.
          refreshHot(sessionId);
        } else if (hot.has(sessionId)) {
          if (!patchHotWithRows(sessionId, rows, finalRanges)) refreshHot(sessionId);
        } else if (committed.sessionHasChrome.get(sessionId) && finalRanges.length > 0) {
          refreshHot(sessionId);
        }
      }
    }
  }
  if (wroteAny) scheduleBudgetCheck();
}

/** Remove the stored copy of ``row`` when it now belongs to ``sessionId``, a
 *  session the store does not keep, unless the stored copy is newer. Returns
 *  the session id it left, if any. */
function applyRemoveMovedRow(
  { tx, sessionDelta }: RowWrite,
  row: WorkbenchMessage,
  sessionId: string,
  observedAt: number,
  existing: StoredMessage | undefined,
): string | null {
  if (!existing || existing.sessionId === sessionId || existing.observedAt > observedAt) return null;
  tx.objectStore(MESSAGES).delete(row.id);
  tx.objectStore(TOMBSTONES).put({ id: row.id, sessionId: existing.sessionId, observedAt } satisfies Tombstone);
  sessionDelta.set(existing.sessionId, (sessionDelta.get(existing.sessionId) ?? 0) - existing.bytes);
  return existing.sessionId;
}

/** The event stream may have missed something: a new stream connected, a page
 *  resumed without proof its stream survived, or the controller leg recovered.
 *  No range keeps a tail claim across it. */
export function noteLocalStoreStreamGap(): void {
  streamEpoch += 1;
}

/** The event stream's connection state changed. Losing it ends every tail
 *  claim at once, before any reconnect: a page read while it is down must not
 *  join an older tail across rows the stream never delivered. Regaining it
 *  ends nothing; the reconnect's catch-up (``noteLocalStoreStreamGap``) does. */
export function noteLocalStoreStreamState(live: boolean): void {
  if (streamLive && !live) streamEpoch += 1;
  streamLive = live;
}

// ---------------------------------------------------------------------------
// Forgetting one session

/** Delete everything stored for ``sessionId`` and void every read of it still
 *  in flight: it was archived, left the reader's Inbox, or the server refused it.
 *  When ``ifNotNewerThan`` is given (a read that observed ``archived``), skip the
 *  forget if a newer active session row has already landed (e.g. restored). */
export async function forgetLocalStoreSession(
  sessionId: string,
  options?: { ifNotNewerThan?: number },
): Promise<void> {
  const ifNotNewerThan = options?.ifNotNewerThan;
  if (ifNotNewerThan === undefined) dropHot(sessionId);
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) {
    await flushStreamRows();
    // Re-drop in case the flushed batch scheduled a hot refresh for this session
    // before the forget transaction below removes it from disk.
    if (ifNotNewerThan === undefined) dropHot(sessionId);
  }
  // The marker this leaves also stops reads started before it, here or in any
  // tab, from admitting the session's streamed rows.
  let forgot = false;
  let hadHeld = false;
  await transact('readwrite', [SESSIONS, MESSAGES, RANGES, TOMBSTONES], async (tx) => {
    const sessions = tx.objectStore(SESSIONS);
    const existing = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
    if (ifNotNewerThan !== undefined && existing && existing.observedAt > ifNotNewerThan) {
      return;
    }
    const messages = tx.objectStore(MESSAGES);
    const keys = await settle(messages.index(BY_SESSION).getAllKeys(sessionKeyRange(sessionId, null, null)));
    for (const key of keys) messages.delete(key);
    const tombstones = tx.objectStore(TOMBSTONES);
    const tombstoneKeys = await settle(tombstones.index(BY_SESSION).getAllKeys(IDBKeyRange.only(sessionId)));
    for (const key of tombstoneKeys) tombstones.delete(key);
    hadHeld = Boolean(existing || keys.length > 0 || tombstoneKeys.length > 0);
    // The marker other tabs' reads of it are checked against.
    tx.objectStore(RANGES).put({ sessionId, ranges: [], forgottenAt: Date.now() } satisfies StoredRanges);
    if (existing) sessions.delete(sessionId);
    forgot = true;
  }, { onQuota: 'wipe' });
  if (forgot && hadHeld) broadcastHotDrops([sessionId]);
  else if (forgot && ifNotNewerThan !== undefined) dropHot(sessionId);
}

/** Clear an empty forget tombstone when an archived session is brought back so
 *  immediate post-restore reads and streamed rows are admitted even within the
 *  same millisecond as the prior forget. */
export async function reopenLocalStoreSession(sessionId: string): Promise<void> {
  await transact('readwrite', [RANGES], async (tx) => {
    const rangesStore = tx.objectStore(RANGES);
    const current = await settle(rangesStore.get(sessionId) as IDBRequest<StoredRanges | undefined>);
    if (!current || current.forgottenAt == null) return;
    if (current.ranges.length === 0) {
      rangesStore.delete(sessionId);
    } else {
      const { forgottenAt: _cleared, ...rest } = current;
      rangesStore.put(rest satisfies StoredRanges);
    }
  });
}

type SessionActivity = {
  session_id?: string | null;
  event?: string;
  visibility?: string;
  project_id?: string | null;
  scope_id?: string | null;
  title?: string | null;
  pinned?: boolean;
  model?: string | null;
  reasoning_effort?: string | null;
  speed?: SessionSpeed;
};

/** A ``session.activity`` event. One that takes the Session out of the
 *  reader's Inbox (archived, or moved to the background) deletes it from the
 *  store. A move into an unreadable project (``project_id`` omitted) forgets
 *  it; a readable move updates stored ``project_id``/``scope_id``. A restore
 *  clears its empty forget tombstone so fresh reads can land. An update patches
 *  the stored row's title, pin, and route fields; if a Bot update omits route
 *  fields, clear stale cached route fields so opening the chat never paints the
 *  old model first. */
export function applyLocalStoreSessionActivity(data: SessionActivity): void {
  if (!data.session_id) return;
  if (data.event === 'archived' || data.visibility === 'background') {
    void forgetLocalStoreSession(data.session_id);
    return;
  }
  if (data.event === 'moved') {
    if (!('project_id' in data)) {
      void forgetLocalStoreSession(data.session_id);
    } else {
      void applyLocalStoreSessionMoved(data.session_id, data.project_id ?? null, data.scope_id ?? null);
    }
    return;
  }
  if (data.event === 'restored') {
    void reopenLocalStoreSession(data.session_id);
    return;
  }
  if (data.event === 'updated') void patchStoredSession(data.session_id, data);
}

/** Patch a cached session's route fields immediately (e.g. after saving partner
 *  settings on this device) so "Open conversation" and every cached topic of
 *  that partner paint the new route at 0ms. */
export function patchLocalStoreSessionRoute(
  sessionId: string,
  route: { agent_name?: string | null; model?: string | null; reasoning_effort?: string | null; speed?: SessionSpeed },
): void {
  const handle = botHandleForSessionId(sessionId);
  if (handle) {
    void writePartnerRoutePatch(handle, route);
    return;
  }
  void writeStoredSessionPatch(sessionId, route);
}

/** Clear stale cached route fields for a partner (or every partner when no
 *  handle is named) after ``bots.changed`` so neither its main chat nor any of
 *  its cached topics paints an old model first. */
export function applyLocalStoreBotsChanged(handle?: string): void {
  const normalized = typeof handle === 'string' && handle.trim() ? handle.trim() : undefined;
  void writePartnerRoutePatch(normalized, {
    agent_name: null,
    model: null,
    reasoning_effort: null,
    speed: null,
  });
}

function matchesPartnerSession(
  sessionId: string,
  row: WorkbenchSession | null | undefined,
  handle?: string,
): boolean {
  if (!handle) {
    return isBotSessionId(sessionId) || row?.visibility === 'topic' || Boolean(row?.partner);
  }
  const partnerSessionId = botSessionIdForHandle(handle);
  return sessionId === partnerSessionId || row?.partner === handle || row?.person_id === partnerSessionId;
}

function applyHotSessionPatch(sessionId: string, patch: Partial<WorkbenchSession>): void {
  const entry = hot.get(sessionId);
  if (!entry) return;
  hotPatches.set(sessionId, (hotPatches.get(sessionId) ?? 0) + 1);
  hot.set(sessionId, { ...entry, session: { ...entry.session, ...patch } });
}

async function patchStoredSession(sessionId: string, data: SessionActivity): Promise<void> {
  const patch: Partial<WorkbenchSession> = {};
  if (typeof data.pinned === 'boolean') patch.pinned = data.pinned;
  if (Object.prototype.hasOwnProperty.call(data, 'title')) patch.title = data.title ?? null;
  if (data.visibility === 'foreground' || data.visibility === 'system' || data.visibility === 'topic') {
    patch.visibility = data.visibility;
  }
  const hasModel = Object.prototype.hasOwnProperty.call(data, 'model');
  const hasEffort = Object.prototype.hasOwnProperty.call(data, 'reasoning_effort');
  const hasSpeed = Object.prototype.hasOwnProperty.call(data, 'speed');
  const routePatch: Partial<WorkbenchSession> = {};
  if (hasModel) routePatch.model = data.model ?? null;
  if (hasEffort) routePatch.reasoning_effort = data.reasoning_effort ?? null;
  if (hasSpeed) routePatch.speed = data.speed ?? null;
  const partnerHandle = botHandleForSessionId(sessionId);
  if (!hasModel && !hasEffort && !hasSpeed && partnerHandle) {
    routePatch.agent_name = null;
    routePatch.model = null;
    routePatch.reasoning_effort = null;
    routePatch.speed = null;
  }
  if (partnerHandle && Object.keys(routePatch).length > 0) {
    if (Object.keys(patch).length > 0) await writeStoredSessionPatch(sessionId, patch);
    await writePartnerRoutePatch(partnerHandle, routePatch);
    return;
  }
  const combined = { ...patch, ...routePatch };
  if (Object.keys(combined).length === 0) return;
  await writeStoredSessionPatch(sessionId, combined);
}

async function writePartnerRoutePatch(
  handle: string | undefined,
  patch: Partial<WorkbenchSession>,
): Promise<void> {
  for (const [id, entry] of hot) {
    if (matchesPartnerSession(id, entry.session, handle)) applyHotSessionPatch(id, patch);
  }
  const anchorId = handle ? botSessionIdForHandle(handle) : MAIN_BOT_SESSION_ID;
  const ticket = ticketFor(anchorId, Date.now());
  const writer = await writerFor(ticket);
  if (!writer) return;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const updatedIds: string[] = [];
  await transact('readwrite', [META, SESSIONS], async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    const sessions = tx.objectStore(SESSIONS);
    const all = await settle(sessions.getAll() as IDBRequest<StoredSession[]>);
    for (const stored of all) {
      if (!stored?.row || Math.max(stored.observedAt, stored.patchedAt ?? 0) > ticket.observedAt) continue;
      if (!matchesPartnerSession(stored.id, stored.row, handle)) continue;
      // Local route patches advance `patchedAt` (so older in-flight reads cannot
      // undo them) but never advance `observedAt` (authoritative server visibility).
      sessions.put({
        ...stored,
        row: { ...stored.row, ...patch },
        patchedAt: ticket.observedAt,
      } satisfies StoredSession);
      updatedIds.push(stored.id);
    }
  });
  for (const id of updatedIds) refreshHot(id);
}

async function writeStoredSessionPatch(sessionId: string, patch: Partial<WorkbenchSession>): Promise<void> {
  applyHotSessionPatch(sessionId, patch);
  const ticket = ticketFor(sessionId, Date.now());
  const writer = await writerFor(ticket);
  if (!writer) return;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  await transact('readwrite', [META, SESSIONS], async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    const sessions = tx.objectStore(SESSIONS);
    const stored = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
    if (!stored?.row || Math.max(stored.observedAt, stored.patchedAt ?? 0) > ticket.observedAt) return;
    // Local metadata patches (title/pin) advance `patchedAt` (stopping older
    // reads from undoing them) without advancing `observedAt` (visibility forget).
    sessions.put({
      ...stored,
      row: { ...stored.row, ...patch },
      patchedAt: ticket.observedAt,
    } satisfies StoredSession);
  });
  refreshHot(sessionId);
}

// ---------------------------------------------------------------------------
// Budget and persistence

let persistenceRequested = false;

/** Decision D5: ask once per document, silently, where the browser decides
 *  without a prompt and the app is installed. A plain browser tab does not ask:
 *  Firefox would show a prompt there. */
async function requestPersistence(): Promise<void> {
  if (persistenceRequested || !isStandalonePwa()) return;
  persistenceRequested = true;
  const storage = typeof navigator === 'undefined' ? undefined : navigator.storage;
  if (!storage?.persist) return;
  let persisted: boolean | null = null;
  try {
    persisted = (await storage.persisted?.()) || (await storage.persist());
  } catch {
    persisted = null;
  }
  await transact('readwrite', [META], async (tx) => {
    const meta = await settle(tx.objectStore(META).get('reader') as IDBRequest<Meta | undefined>);
    if (meta) tx.objectStore(META).put({ ...meta, persisted } satisfies Meta);
  }, { onQuota: 'wipe' });
  // The browser may answer after a page showed the diagnostics: tell it.
  for (const listener of [...diagnosticsListeners]) listener();
}

const diagnosticsListeners = new Set<() => void>();

/** Called when what ``readLocalStoreDiagnostics`` reports may have changed
 *  without a reader change: the answer to the persistence request landed. */
export function subscribeLocalStoreDiagnostics(listener: () => void): () => void {
  diagnosticsListeners.add(listener);
  return () => {
    diagnosticsListeners.delete(listener);
  };
}

/** The bytes the store may use: decision D2's budget, or half the origin quota
 *  when that is smaller. */
export async function localStoreBudget(): Promise<number> {
  try {
    const estimate = await navigator.storage?.estimate?.();
    if (estimate?.quota && estimate.quota > 0) return Math.min(LOCAL_STORE_BUDGET_BYTES, estimate.quota / 2);
  } catch {
    // Fall back to the budget alone; a quota error still evicts.
  }
  return LOCAL_STORE_BUDGET_BYTES;
}

let budgetCheckTimer: ReturnType<typeof setTimeout> | null = null;
let lastBudgetCheck = 0;

function scheduleBudgetCheck(): void {
  if (budgetCheckTimer) return;
  const wait = Math.max(0, lastBudgetCheck + BUDGET_CHECK_INTERVAL_MS - Date.now());
  budgetCheckTimer = setTimeout(() => {
    budgetCheckTimer = null;
    lastBudgetCheck = Date.now();
    void evictForSpace(false);
  }, wait);
}

/** Evict whole sessions, least recently active first, until the store is under
 *  its budget (or, after a quota failure, until one session is gone). The main
 *  Bot's session, pinned sessions, and the most recently active ones go last.
 *  Also purges tombstones no answer can still be raced by. Returns whether it
 *  freed anything. */
async function evictForSpace(quotaFailure: boolean): Promise<boolean> {
  const budget = quotaFailure ? 0 : await localStoreBudget();
  const db = await openDb();
  if (!db) return false;
  let freed = false;
  const evicted: string[] = [];
  try {
    const tx = db.transaction([SESSIONS, MESSAGES, RANGES, TOMBSTONES], 'readwrite');
    const tombstones = tx.objectStore(TOMBSTONES);
    const expired = await settle(
      tombstones.index(BY_OBSERVED).getAllKeys(IDBKeyRange.upperBound(Date.now() - TOMBSTONE_TTL_MS)),
    );
    for (const key of expired) tombstones.delete(key);
    // Forget markers outlive every answer read before them, and no longer.
    const records = await settle(tx.objectStore(RANGES).getAll() as IDBRequest<StoredRanges[]>);
    for (const record of records) {
      if (record.forgottenAt == null || record.forgottenAt >= Date.now() - TOMBSTONE_TTL_MS) continue;
      // A stale forget marker goes; ranges and fresh `purgedAt` fences stay.
      if (record.ranges.length === 0 && record.purgedAt == null) {
        tx.objectStore(RANGES).delete(record.sessionId);
      } else {
        const { forgottenAt: _expired, ...rest } = record;
        tx.objectStore(RANGES).put(rest satisfies StoredRanges);
      }
    }
    const sessions = await settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>);
    let total = sessions.reduce((sum, session) => sum + session.bytes, 0);
    if (quotaFailure || total > budget) {
      const target = budget * EVICTION_TARGET;
      const byRecency = [...sessions].sort((a, b) => recency(b) - recency(a));
      const recent = new Set(byRecency.slice(0, PROTECTED_RECENT_SESSIONS).map((session) => session.id));
      const evictable = byRecency
        .filter((session) => session.bytes > 0)
        .sort((a, b) => evictionRank(a, recent) - evictionRank(b, recent) || recency(a) - recency(b));
      for (const session of evictable) {
        if (!quotaFailure && total <= target) break;
        const keys = await settle(
          tx.objectStore(MESSAGES).index(BY_SESSION).getAllKeys(sessionKeyRange(session.id, null, null)),
        );
        for (const key of keys) tx.objectStore(MESSAGES).delete(key);
        // Evicted like a forget: an answer read before now would put back older
        // copies of what was just removed, so the marker refuses it.
        tx.objectStore(RANGES).put({ sessionId: session.id, ranges: [], forgottenAt: Date.now() } satisfies StoredRanges);
        tx.objectStore(SESSIONS).put({ ...session, bytes: 0, media: undefined } satisfies StoredSession);
        total -= session.bytes;
        freed = true;
        evicted.push(session.id);
        if (quotaFailure) break;
      }
    }
    await done(tx);
  } catch {
    return false;
  }
  for (const sessionId of evicted) dropHot(sessionId);
  return freed;
}

/** How recently the conversation was active, by the server's clock: its session
 *  row or the newest message stored for it. With neither, when this device last
 *  wrote it. */
const recency = (session: StoredSession): number => Date.parse(session.lastActiveAt) || session.touchedAt;

/** Lower ranks go first. */
function evictionRank(session: StoredSession, recent: Set<string>): number {
  if (session.id === MAIN_BOT_SESSION_ID) return 3;
  if (session.row?.pinned) return 2;
  if (recent.has(session.id)) return 1;
  return 0;
}

// ---------------------------------------------------------------------------
// Reading (the chat page's local-first read path, docs/plans/local-sync-store.md
// section 4.3, is its first caller)

export type LocalStoreWindow = {
  session: WorkbenchSession | null;
  /** Transcript rows in server order, newest last. */
  messages: WorkbenchMessage[];
  /** Whether every row from the oldest returned one to the newest is on the
   *  device, and whether nothing older exists. */
  contiguous: boolean;
  startReached: boolean;
};

/** Up to ``limit`` of the session's newest stored rows, or those just older than
 *  ``before``, with what the store can vouch for about them. */
export function readLocalStoreWindow(
  sessionId: string,
  { before = null, limit = 50 }: { before?: OrderKey | null; limit?: number } = {},
): Promise<LocalStoreWindow | null> {
  return readAsReader([SESSIONS, MESSAGES, RANGES], async (tx) => {
    const { session, messages, contiguous, startReached } = await windowIn(tx, sessionId, before, limit);
    return { session: session?.row ?? null, messages, contiguous, startReached } satisfies LocalStoreWindow;
  });
}

const drawnIn = (chrome: LocalStoreChatChrome | undefined) => (row: WorkbenchMessage): boolean => (
  !(chrome?.details_hidden && isDetailMessage(row))
);

async function windowIn(
  tx: IDBTransaction,
  sessionId: string,
  before: OrderKey | null,
  limit: number,
): Promise<Omit<LocalStoreWindow, 'session'> & { session: StoredSession | undefined; ranges: StoredRanges['ranges'] }> {
  const session = await settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>);
  const ranges = (await settle(tx.objectStore(RANGES).get(sessionId) as IDBRequest<StoredRanges | undefined>))?.ranges ?? [];
  const drawn = drawnIn(session?.chrome);
  const rows: StoredMessage[] = [];
  const upper = before ? IDBKeyRange.bound([sessionId], [sessionId, before.at, before.id], false, true) : sessionKeyRange(sessionId, null, null);
  await new Promise<void>((resolve, reject) => {
    const cursor = tx.objectStore(MESSAGES).index(BY_SESSION).openCursor(upper, 'prev');
    cursor.onsuccess = () => {
      const current = cursor.result;
      // One past the limit says whether anything older is stored.
      if (!current || rows.length > limit) {
        resolve();
        return;
      }
      if (drawn((current.value as StoredMessage).row)) rows.push(current.value as StoredMessage);
      current.continue();
    };
    cursor.onerror = () => reject(cursor.error);
  });
  const olderStored = rows.length > limit;
  if (olderStored) rows.length = limit;
  rows.reverse();
  const token = currentStreamToken();
  const contiguous = rows.length > 0
    && ranges.some((range) => isCovered([range], orderKeyOf(rows[0].row), token) && isCovered([range], orderKeyOf(rows[rows.length - 1].row), token));
  const startReached = rows.length > 0 && !olderStored
    && ranges.some((range) => range.from === null && isCovered([range], orderKeyOf(rows[0].row), token));
  return { session, ranges, messages: rows.map((row) => row.row), contiguous, startReached };
}

// ---------------------------------------------------------------------------
// A conversation as its chat paints it, and the hot set

/** What a session's bootstrap says around its transcript, kept with it so a
 *  chat opened again renders whole before its bootstrap answers. Agents are
 *  opaque here; the chat page reads them. */
export type LocalStoreChatChrome = {
  agents: unknown[];
  default_agent_name: string | null;
  can_chat: boolean;
  chat_message_font_size: number | null;
  /** This chat does not draw what woke the partner, so it is painted and counted without it. */
  details_hidden?: boolean;
};

/** A conversation as its chat paints it: its row, its bootstrap's chrome, its
 *  newest stored rows (as many as a bootstrap returns), and the cursor for the
 *  page before them, as the server would give it (null at the start of history). */
export type LocalStoreChat = {
  session: WorkbenchSession;
  chrome: LocalStoreChatChrome;
  messages: WorkbenchMessage[];
  next_before_id: string | null;
};

/** Conversations held in memory, so a chat opened again paints in the commit
 *  that opens it (plan section 4.3, the hot mirror). */
const HOT_SESSIONS = 40;
/** Loaded eagerly at boot; the remainder of ``HOT_SESSIONS`` backfills in idle slices. */
const EAGER_HOT_SESSIONS = 6;
const DEFERRED_HOT_CHUNK = 8;
const HOT_ROWS = 50;
// Least recently written or read first. It holds only the current reader's:
// every wipe and every reader change empties it at once, and a read that
// started before one is dropped.
const hot = new Map<string, LocalStoreChat>();
// Advanced by every clear, and per session by every forget or eviction, so a
// read that started before one cannot put back what it removed.
let hotGeneration = 0;
let seenHotEpoch = readLocalStoreHotEpoch();
let seenHotDropToken = readLatestHotDropToken();
const hotDrops = new Map<string, number>();

function syncHotInvalidations(): void {
  const currentHotEpoch = readLocalStoreHotEpoch();
  if (currentHotEpoch !== seenHotEpoch) {
    seenHotEpoch = currentHotEpoch;
    seenHotDropToken = readLatestHotDropToken();
    clearHot();
    return;
  }
  const dropUpdate = readLocalStoreHotDropsSince(seenHotDropToken);
  if (dropUpdate.token !== seenHotDropToken) {
    seenHotDropToken = dropUpdate.token;
    if (dropUpdate.clearAll) {
      clearHot();
    } else {
      for (const id of dropUpdate.ids) dropHot(id);
    }
  }
}

function broadcastHotDrops(ids: readonly string[]): void {
  if (ids.length === 0) return;
  for (const id of ids) dropHot(id);
  seenHotDropToken = recordLocalStoreHotDrops(ids);
}
// Advanced on every incremental RAM patch so an older in-flight ``loadHot``
// cannot overwrite a fresher in-memory stream update.
const hotPatches = new Map<string, number>();
// Sessions whose RAM entry was invalidated by a page/session write and are
// awaiting a full reload from disk via ``refreshHot`` -> ``loadHot``.
const hotReloadPending = new Map<string, number>();
// Count of in-flight non-backfill ``loadHot`` reads per session.
const inFlightFullHotLoads = new Map<string, number>();
const hotDirty = new Set<string>();
let hotFlushScheduled = false;
let cancelHotBackfill: (() => void) | null = null;

type IdleScope = {
  requestIdleCallback?: (callback: () => void, options?: { timeout: number }) => number;
  cancelIdleCallback?: (handle: number) => void;
};

function scheduleHotIdle(run: () => void): () => void {
  const scope = globalThis as IdleScope;
  if (typeof scope.requestIdleCallback === 'function') {
    const handle = scope.requestIdleCallback(run, { timeout: 4000 });
    return () => scope.cancelIdleCallback?.(handle);
  }
  const timer = setTimeout(run, 1500);
  return () => clearTimeout(timer);
}

async function chatIn(tx: IDBTransaction, sessionId: string): Promise<LocalStoreChat | null> {
  const { session, ranges, messages, contiguous, startReached } = await windowIn(tx, sessionId, null, HOT_ROWS);
  // Kept, chatted in (a bootstrap was stored), and with no gap among the rows
  // it would paint.
  if (!session?.row || !session.chrome || ranges.length === 0) return null;
  if (messages.length > 0 && !contiguous) return null;
  return {
    session: session.row,
    chrome: session.chrome,
    messages,
    next_before_id: startReached ? null : (messages[0]?.id ?? null),
  };
}

function holdHot(sessionId: string, chat: LocalStoreChat | null): void {
  hot.delete(sessionId);
  if (!chat) return;
  hot.set(sessionId, chat);
  for (const old of [...hot.keys()].slice(0, Math.max(0, hot.size - HOT_SESSIONS))) hot.delete(old);
}

function holdHotBackfill(sessionId: string, chat: LocalStoreChat | null): void {
  if (!chat || hot.has(sessionId) || hot.size >= HOT_SESSIONS) return;
  const existing = [...hot.entries()];
  hot.clear();
  hot.set(sessionId, chat);
  for (const [id, value] of existing) hot.set(id, value);
}

/** Incrementally patch a hot session's in-memory 50-row window after a stream
 *  batch commits, avoiding a second IDB transaction and 51-row cursor read.
 *  Returns false only when an order-key shift could pull an older row from disk. */
function patchHotWithRows(
  sessionId: string,
  rows: readonly WorkbenchMessage[],
  finalRanges: readonly CoverageRange[],
): boolean {
  const entry = hot.get(sessionId);
  if (!entry) return true;
  if (finalRanges.length === 0) {
    hotPatches.set(sessionId, (hotPatches.get(sessionId) ?? 0) + 1);
    holdHot(sessionId, null);
    return true;
  }
  const nextMessages = [...entry.messages];
  let hadOlder = entry.messages.length > 0 && entry.next_before_id !== null;
  for (const row of rows.filter(drawnIn(entry.chrome))) {
    const newKey = orderKeyOf(row);
    const existingIndex = nextMessages.findIndex((item) => item.id === row.id);
    if (existingIndex !== -1) {
      if (!shouldAcceptIncomingRevision(nextMessages[existingIndex]!, row)) {
        continue;
      }
      const oldKey = orderKeyOf(nextMessages[existingIndex]!);
      if (compareKeys(oldKey, newKey) === 0) {
        nextMessages[existingIndex] = row;
        continue;
      }
      if (hadOlder && compareKeys(newKey, orderKeyOf(nextMessages[0]!)) < 0) {
        return false;
      }
      nextMessages.splice(existingIndex, 1);
    } else if (nextMessages.length >= HOT_ROWS && compareKeys(newKey, orderKeyOf(nextMessages[0]!)) < 0) {
      hadOlder = true;
      continue;
    }
    if (nextMessages.length === 0 || compareKeys(newKey, orderKeyOf(nextMessages[nextMessages.length - 1]!)) > 0) {
      nextMessages.push(row);
    } else {
      let insertAt = nextMessages.length;
      while (insertAt > 0 && compareKeys(newKey, orderKeyOf(nextMessages[insertAt - 1]!)) < 0) {
        insertAt -= 1;
      }
      nextMessages.splice(insertAt, 0, row);
    }
    if (nextMessages.length > HOT_ROWS) {
      nextMessages.shift();
      hadOlder = true;
    }
  }
  if (nextMessages.length === 0) {
    hotPatches.set(sessionId, (hotPatches.get(sessionId) ?? 0) + 1);
    holdHot(sessionId, { ...entry, messages: [], next_before_id: null });
    return true;
  }
  const token = currentStreamToken();
  const firstKey = orderKeyOf(nextMessages[0]!);
  const lastKey = orderKeyOf(nextMessages[nextMessages.length - 1]!);
  const contiguous = finalRanges.some(
    (range) => isCovered([range], firstKey, token) && isCovered([range], lastKey, token),
  );
  hotPatches.set(sessionId, (hotPatches.get(sessionId) ?? 0) + 1);
  if (!contiguous) {
    holdHot(sessionId, null);
    return true;
  }
  const startReached = !hadOlder
    && finalRanges.some((range) => range.from === null && isCovered([range], firstKey, token));
  holdHot(sessionId, {
    ...entry,
    messages: nextMessages,
    next_before_id: startReached ? null : nextMessages[0]!.id,
  });
  return true;
}

function clearHot(): void {
  cancelHotBackfill?.();
  cancelHotBackfill = null;
  hot.clear();
  hotDirty.clear();
  hotPatches.clear();
  hotReloadPending.clear();
  hotGeneration += 1;
}

function dropHot(sessionId: string): void {
  hot.delete(sessionId);
  hotDirty.delete(sessionId);
  hotReloadPending.delete(sessionId);
  hotDrops.set(sessionId, (hotDrops.get(sessionId) ?? 0) + 1);
}

/** Read ``sessionIds`` for the hot set, and hold what is still current then. */
async function loadHot(
  reader: string,
  sessionIds: readonly string[],
  { backfill = false }: { backfill?: boolean } = {},
): Promise<Map<string, LocalStoreChat | null>> {
  const generation = hotGeneration;
  const drops = new Map(sessionIds.map((id) => [id, hotDrops.get(id) ?? 0]));
  const reloadTokens = new Map(sessionIds.map((id) => [id, hotReloadPending.get(id) ?? 0]));
  if (!backfill) {
    for (const id of sessionIds) {
      inFlightFullHotLoads.set(id, (inFlightFullHotLoads.get(id) ?? 0) + 1);
    }
  }
  const found = await readAsReader([SESSIONS, MESSAGES, RANGES], async (tx) => {
    // Capture patch counters once the readonly transaction is open (after any
    // pre-read stream flush) so patches committed before this snapshot never
    // discard the fresher disk read.
    const patchesAtRead = new Map(sessionIds.map((id) => [id, hotPatches.get(id) ?? 0]));
    const chats = new Map<string, LocalStoreChat | null>();
    for (const id of sessionIds) chats.set(id, await chatIn(tx, id));
    return { chats, patchesAtRead };
  }).finally(() => {
    if (!backfill) {
      for (const id of sessionIds) {
        const next = (inFlightFullHotLoads.get(id) ?? 1) - 1;
        if (next <= 0) inFlightFullHotLoads.delete(id);
        else inFlightFullHotLoads.set(id, next);
      }
    }
  });
  if (!found || generation !== hotGeneration || getLocalSnapshotPrincipal() !== reader) return new Map();
  // A conversation forgotten or evicted while the read was out is neither held
  // nor returned: whoever asked would paint it.
  const current = new Map<string, LocalStoreChat | null>();
  for (const [id, chat] of found.chats) {
    if ((hotDrops.get(id) ?? 0) !== drops.get(id)) continue;
    if ((hotPatches.get(id) ?? 0) !== found.patchesAtRead.get(id)) {
      if (!backfill) refreshHot(id);
      current.set(id, hot.get(id) ?? chat);
      continue;
    }
    if (backfill) holdHotBackfill(id, chat);
    else holdHot(id, chat);
    if ((hotReloadPending.get(id) ?? 0) === reloadTokens.get(id)) {
      hotReloadPending.delete(id);
    }
    current.set(id, chat);
  }
  return current;
}

/** A write touched ``sessionId``: read it again for the hot set, together with
 *  the other writes of this moment. */
function refreshHot(sessionId: string): void {
  hotReloadPending.set(sessionId, (hotReloadPending.get(sessionId) ?? 0) + 1);
  hotDirty.add(sessionId);
  if (hotFlushScheduled) return;
  hotFlushScheduled = true;
  queueMicrotask(() => {
    hotFlushScheduled = false;
    const reader = getLocalSnapshotPrincipal();
    const ids = [...hotDirty];
    hotDirty.clear();
    if (reader && ids.length > 0) void loadHot(reader, ids);
  });
}

/** The reader's most recently active conversations, as soon as the store is
 *  theirs: the newest handful eagerly so boot is not saturated by 40×51
 *  structured-cloned messages, and the rest in idle slices. */
async function fillHot(reader: string): Promise<void> {
  const generation = hotGeneration;
  const ids = await readAsReader([SESSIONS], async (tx) => {
    const sessions = await settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>);
    return sessions
      .filter((session) => session.chrome && session.bytes > 0)
      .sort((a, b) => recency(a) - recency(b))
      .slice(-HOT_SESSIONS)
      .map((session) => session.id);
  });
  if (!ids || ids.length === 0 || generation !== hotGeneration || getLocalSnapshotPrincipal() !== reader) return;
  const eager = ids.slice(-EAGER_HOT_SESSIONS);
  const remaining = ids.slice(0, Math.max(0, ids.length - EAGER_HOT_SESSIONS)).reverse();
  if (eager.length > 0) await loadHot(reader, eager);
  if (remaining.length === 0 || generation !== hotGeneration || getLocalSnapshotPrincipal() !== reader) return;

  const pumpBackfill = () => {
    cancelHotBackfill = null;
    if (generation !== hotGeneration || getLocalSnapshotPrincipal() !== reader || hot.size >= HOT_SESSIONS) return;
    const chunk: string[] = [];
    while (remaining.length > 0 && chunk.length < DEFERRED_HOT_CHUNK) {
      const id = remaining.shift()!;
      if (!hot.has(id)) chunk.push(id);
    }
    if (chunk.length === 0) return;
    void loadHot(reader, chunk, { backfill: true }).then(() => {
      if (remaining.length > 0 && generation === hotGeneration && getLocalSnapshotPrincipal() === reader && hot.size < HOT_SESSIONS) {
        cancelHotBackfill = scheduleHotIdle(pumpBackfill);
      }
    });
  };
  cancelHotBackfill = scheduleHotIdle(pumpBackfill);
}

/** The conversation as its chat paints it, from memory, for the reader this
 *  document names: synchronous, so a chat can paint it in the commit that opens
 *  it. Null when this document does not hold it. */
export function knownLocalStoreChat(sessionId: string): LocalStoreChat | null {
  if (isLocalStoreHidden()) return null;
  syncHotInvalidations();
  return hot.get(sessionId) ?? null;
}

/** The conversation as its chat paints it, from IndexedDB; held in memory too. */
export async function readLocalStoreChat(sessionId: string): Promise<LocalStoreChat | null> {
  const reader = getLocalSnapshotPrincipal();
  if (!reader || isLocalStoreHidden(reader)) return null;
  syncHotInvalidations();
  return (await loadHot(reader, [sessionId])).get(sessionId) ?? null;
}

/** Stored rows next to a row the reader has, in server order, with what the
 *  store can vouch for: only rows on the stretch the store holds in full around
 *  that row, so nothing is missing between them and it (plan section 4.3). */
export type LocalStoreHistory = {
  messages: WorkbenchMessage[];
  /** More such rows are stored beyond the ones returned. */
  moreStored: boolean;
  /** Nothing older exists: the stretch reaches the start of history. */
  startReached: boolean;
  /** Present and true only when the stretch is unverified under the Phase 2
   *  change log (after a reset, incarnation rotation, or pre-cursor history). */
  unverified?: true;
};

/** Up to ``limit`` stored rows of ``sessionId`` with keys from ``low`` to
 *  ``high`` (null for open; ``low`` inclusive, ``high`` inclusive unless
 *  ``highExclusive``), walked from the high end (``newestFirst``) or the low
 *  end; ``more`` says more remain. */
function rowsBetween(
  tx: IDBTransaction,
  sessionId: string,
  { low, high, highExclusive = false, newestFirst, limit, drawn }: {
    low: OrderKey | null;
    high: OrderKey | null;
    highExclusive?: boolean;
    newestFirst: boolean;
    limit: number;
    drawn: (row: WorkbenchMessage) => boolean;
  },
): Promise<{ rows: WorkbenchMessage[]; more: boolean }> {
  // An empty stretch (the row is the first one the stretch holds) has no keys,
  // and IndexedDB refuses such a bound rather than matching nothing.
  if (low && high && (highExclusive ? compareKeys(low, high) >= 0 : compareKeys(low, high) > 0)) {
    return Promise.resolve({ rows: [], more: false });
  }
  const lower = low ? [sessionId, low.at, low.id] : [sessionId];
  const upper = high ? [sessionId, high.at, high.id] : [sessionId, []];
  const range = IDBKeyRange.bound(lower, upper, false, high !== null && highExclusive);
  const rows: WorkbenchMessage[] = [];
  return new Promise((resolve, reject) => {
    const cursor = tx.objectStore(MESSAGES).index(BY_SESSION).openCursor(range, newestFirst ? 'prev' : 'next');
    cursor.onsuccess = () => {
      const current = cursor.result;
      if (!current || rows.length > limit) {
        const more = rows.length > limit;
        if (more) rows.length = limit;
        resolve({ rows: newestFirst ? rows.reverse() : rows, more });
        return;
      }
      const { row } = current.value as StoredMessage;
      if (drawn(row)) rows.push(row);
      current.continue();
    };
    cursor.onerror = () => reject(cursor.error);
  });
}

/** Up to ``limit`` stored rows just older than ``row``, joined to it: the page a
 *  chat can show at once when the reader scrolls past ``row``, before the
 *  server's page for the same stretch answers. */
export function readLocalStoreOlder(sessionId: string, row: WorkbenchMessage, limit = 50): Promise<LocalStoreHistory | null> {
  return readAsReader([SESSIONS, MESSAGES, RANGES], async (tx) => {
    const [storedSession, rangeRecord] = await Promise.all([
      settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>),
      settle(tx.objectStore(RANGES).get(sessionId) as IDBRequest<StoredRanges | undefined>),
    ]);
    const drawn = drawnIn(storedSession?.chrome);
    const ranges = rangeRecord?.ranges ?? [];
    const token = currentStreamToken();
    const span = contiguousSpanAt(ranges, orderKeyOf(row), token);
    if (!span) return { messages: [], moreStored: false, startReached: false };
    const { rows, more } = await rowsBetween(tx, sessionId, {
      low: span.from, high: orderKeyOf(row), highExclusive: true, newestFirst: true, limit, drawn,
    });
    // Verified for local-only scroll-up ONLY when every returned row lies inside
    // a verified stretch AND this room has a sync cursor pulled to end on the
    // current continuous stream.
    const roomSynced = Boolean(
      storedSession?.syncCursor
      && storedSession.syncedStreamToken === token,
    );
    const rowsVerified = rows.every((msg) => isKeyVerifiedInSpan(span.parts, orderKeyOf(msg), token));
    const verified = roomSynced && rowsVerified;
    return {
      messages: rows,
      moreStored: more,
      startReached: !more && span.from === null,
      ...(rows.length > 0 && !verified ? { unverified: true as const } : {}),
    };
  });
}

/** A window of stored rows around the row ``anchorId`` (a deep link): up to
 *  ``limit`` on each side, joined to it; null when the store does not hold the
 *  anchor on a stretch it holds in full. ``reachesTail``: nothing newer exists,
 *  as far as the store can tell while its stream stayed continuous. */
export function readLocalStoreAround(
  sessionId: string,
  anchorId: string,
  limit = 50,
): Promise<(LocalStoreHistory & { reachesTail: boolean }) | null> {
  return readAsReader([SESSIONS, MESSAGES, RANGES], async (tx) => {
    const [storedSession, anchor, rangeRecord] = await Promise.all([
      settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>),
      settle(tx.objectStore(MESSAGES).get(anchorId) as IDBRequest<StoredMessage | undefined>),
      settle(tx.objectStore(RANGES).get(sessionId) as IDBRequest<StoredRanges | undefined>),
    ]);
    const drawn = drawnIn(storedSession?.chrome);
    if (!anchor || anchor.sessionId !== sessionId) return null;
    const ranges = rangeRecord?.ranges ?? [];
    const key = orderKeyOf(anchor.row);
    const token = currentStreamToken();
    const span = contiguousSpanAt(ranges, key, token);
    if (!span) return null;
    const older = await rowsBetween(tx, sessionId, { low: span.from, high: key, highExclusive: true, newestFirst: true, limit, drawn });
    const toTail = span.reachesTail;
    // From the anchor itself (``low`` is inclusive), so one more than ``limit``.
    const newer = await rowsBetween(tx, sessionId, { low: key, high: toTail ? null : span.to, newestFirst: false, limit: limit + 1, drawn });
    const roomSynced = Boolean(
      storedSession?.syncCursor
      && storedSession.syncedStreamToken === token,
    );
    const combined = [...older.rows, ...newer.rows];
    const rowsVerified = combined.every((msg) => isKeyVerifiedInSpan(span.parts, orderKeyOf(msg), token));
    const verified = roomSynced && rowsVerified;
    return {
      messages: combined,
      moreStored: older.more,
      startReached: !older.more && span.from === null,
      reachesTail: toTail && !newer.more,
      ...(combined.length > 0 && !verified ? { unverified: true as const } : {}),
    };
  });
}

/** Freshness of one stored conversation, for deciding whether idle warming
 *  needs to fetch or refresh its bootstrap without polluting the hot set. */
export type LocalStoreWarmState = {
  /** Whether the store holds paintable chrome and contiguous tail coverage. */
  paintable: boolean;
  /** The newest activity timestamp the store holds for this session. */
  lastActiveAt: string;
  /** When the newest bootstrap chrome was observed (ms since epoch). */
  chromeObservedAt: number;
};

/** One non-archived conversation held on the device, for offline Inbox and
 *  sidebar fallbacks (docs/plans/local-sync-store.md section 4.3). */
export type LocalStoreStoredSession = {
  session: WorkbenchSession;
  lastActiveAt: string;
  canChat: boolean;
  /** Latest drawn message matching the server's `inboxPreview` policy (Agent/system
   *  reply). Null when the stored tail holds no previewable reply. */
  latestPreviewMessage: WorkbenchMessage | null;
  /** Latest human-visible message for the row's second line (never raw `harness`
   *  trigger text), with its speaker resolved for the current reader. */
  latestSummaryMessage: WorkbenchMessage | null;
  summary: RowSummary | null;
};

const SUMMARY_SCAN_LIMIT = 50;
const SUMMARY_MAX_CHARS = 200;

function isStoredSessionActive(stored: StoredSession, rangeRecord: StoredRanges | undefined): boolean {
  if (!stored.row || stored.row.status === 'archived') return false;
  if (rangeRecord?.forgottenAt != null && rangeRecord.forgottenAt >= stored.observedAt) return false;
  return true;
}

function isHumanSummaryMessage(row: WorkbenchMessage): boolean {
  const spec = specFor(row.type);
  return spec.transcript && spec.render !== 'harness' && row.type !== 'interim';
}

function isInboxPreviewMessage(row: WorkbenchMessage): boolean {
  const spec = specFor(row.type);
  return spec.inboxPreview && spec.render !== 'harness';
}

function speakerForReader(row: WorkbenchMessage, reader: string): RowSpeaker | undefined {
  const body = row.content && typeof row.content === 'object' ? row.content as Record<string, unknown> : null;
  const annotation = body?.annotation && typeof body.annotation === 'object'
    ? body.annotation as Record<string, unknown>
    : null;
  const isPerson = row.type === 'annotation'
    ? annotation?.direction === 'user'
    : row.type === 'user' && row.author === 'user';
  if (!isPerson) return undefined;
  const authorId = typeof row.author_id === 'string' && row.author_id ? row.author_id : null;
  const normalizedReader = reader.startsWith('remote:') ? reader.slice('remote:'.length) : reader;
  if (
    (authorId && (authorId === reader || authorId === normalizedReader))
    || (reader === 'local' && (!authorId || authorId === 'local'))
  ) {
    return { kind: 'you' };
  }
  const authorName = typeof row.author_name === 'string' ? row.author_name.trim() : '';
  return authorName ? { kind: 'person', name: authorName } : undefined;
}

function summaryForRow(row: WorkbenchMessage, reader: string): RowSummary | null {
  const speaker = speakerForReader(row, reader);
  const text = typeof row.text === 'string' ? row.text.replace(/\s+/g, ' ').trim().slice(0, SUMMARY_MAX_CHARS) : '';
  if (text) {
    return speaker ? { text, speaker } : { text };
  }
  if (row.type === 'annotation') {
    return speaker ? { text: '', kind: 'annotation', speaker } : { text: '', kind: 'annotation' };
  }
  return null;
}

/** Whether ``sessionId`` can paint from the store right now and how fresh it is,
 *  without touching or evicting the in-memory hot set. */
export function readLocalStoreWarmState(sessionId: string): Promise<LocalStoreWarmState | null> {
  return readAsReader([SESSIONS, MESSAGES, RANGES], async (tx) => {
    const stored = await settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>);
    const rangeRecord = await settle(tx.objectStore(RANGES).get(sessionId) as IDBRequest<StoredRanges | undefined>);
    if (!stored || !isStoredSessionActive(stored, rangeRecord)) return null;
    if (!stored.chrome || !rangeRecord || rangeRecord.ranges.length === 0 || rangeRecord.tailGap) return null;
    const chat = await chatIn(tx, sessionId);
    if (!chat) return null;
    const newest = chat.messages.at(-1);
    const newestAt = newest ? (newest.delivered_at || newest.created_at || '') : '';
    const lastActiveAt = laterTime(
      stored.transcriptActiveAt ?? rangeRecord.ranges.at(-1)?.to?.at ?? '',
      newestAt,
    );
    return {
      paintable: true,
      lastActiveAt,
      chromeObservedAt: stored.chromeObservedAt ?? stored.observedAt,
    };
  });
}

/** Fast metadata index of stored active sessions for ranking warm candidates
 *  (unstored or tail-gapped first, then stale), in one readonly transaction
 *  without scanning message rows or touching the hot set. Returns null when
 *  the store cannot be read or claimed so callers do not warm into a broken store. */
export function readLocalStoreWarmIndex(): Promise<Map<string, LocalStoreWarmState> | null> {
  return readAsReader([SESSIONS, RANGES], async (tx) => {
    const [sessions, rangeRecords] = await Promise.all([
      settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>),
      settle(tx.objectStore(RANGES).getAll() as IDBRequest<StoredRanges[]>),
    ]);
    const rangesBySession = new Map(rangeRecords.map((record) => [record.sessionId, record]));
    const index = new Map<string, LocalStoreWarmState>();
    for (const stored of sessions) {
      const rangeRecord = rangesBySession.get(stored.id);
      if (!isStoredSessionActive(stored, rangeRecord)) continue;
      const paintable = Boolean(
        stored.chrome
        && rangeRecord
        && rangeRecord.ranges.length > 0
        && !rangeRecord.tailGap,
      );
      // Use transcript-covered activity (never session-only metadata reads) so
      // `recordLocalStoreSession` cannot mask missing replies from idle warming.
      const lastActiveAt = stored.transcriptActiveAt ?? rangeRecord?.ranges.at(-1)?.to?.at ?? '';
      index.set(stored.id, {
        paintable,
        lastActiveAt,
        chromeObservedAt: stored.chromeObservedAt ?? stored.observedAt,
      });
    }
    return index;
  });
}

async function latestMessagesIn(
  tx: IDBTransaction,
  sessionId: string,
  chrome: LocalStoreChatChrome | undefined,
): Promise<{ preview: WorkbenchMessage | null; summary: WorkbenchMessage | null }> {
  const drawn = drawnIn(chrome);
  const range = IDBKeyRange.bound([sessionId], [sessionId, []]);
  let preview: WorkbenchMessage | null = null;
  let summary: WorkbenchMessage | null = null;
  let scanned = 0;
  return new Promise((resolve, reject) => {
    const cursor = tx.objectStore(MESSAGES).index(BY_SESSION).openCursor(range, 'prev');
    cursor.onsuccess = () => {
      const current = cursor.result;
      if (!current || scanned >= SUMMARY_SCAN_LIMIT || (preview && summary)) {
        resolve({ preview, summary });
        return;
      }
      const { row } = current.value as StoredMessage;
      if (drawn(row)) {
        scanned += 1;
        if (!summary && isHumanSummaryMessage(row)) summary = row;
        if (!preview && isInboxPreviewMessage(row)) preview = row;
      }
      current.continue();
    };
    cursor.onerror = () => reject(cursor.error);
  });
}

function compareStoredSessionsDesc(a: { lastActiveAt: string; id: string }, b: { lastActiveAt: string; id: string }): number {
  const ta = Date.parse(a.lastActiveAt);
  const tb = Date.parse(b.lastActiveAt);
  if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return tb - ta;
  if (a.lastActiveAt !== b.lastActiveAt) return a.lastActiveAt < b.lastActiveAt ? 1 : -1;
  if (a.id === b.id) return 0;
  return a.id < b.id ? 1 : -1;
}

/** Stored non-archived conversations for the current reader, newest activity
 *  first. Used for offline Inbox and sidebar fallbacks without widening access
 *  beyond what this reader has already stored. */
export function listLocalStoreSessions(options: {
  /** When given (including ``null`` for root), keep only sessions in that place. */
  projectId?: string | null;
  /** Exclude Bot main chats (the topic list does not show them). */
  excludeBots?: boolean;
  /** Include background/system sessions (default false: user lists only). */
  includeBackground?: boolean;
  limit?: number;
} = {}): Promise<LocalStoreStoredSession[]> {
  const filterProject = Object.prototype.hasOwnProperty.call(options, 'projectId');
  return readAsReader([SESSIONS, MESSAGES, RANGES], async (tx, meta) => {
    const reader = meta.reader ?? '';
    const [sessions, rangeRecords] = await Promise.all([
      settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>),
      settle(tx.objectStore(RANGES).getAll() as IDBRequest<StoredRanges[]>),
    ]);
    const rangesBySession = new Map(rangeRecords.map((record) => [record.sessionId, record]));
    const matched: Array<{ stored: StoredSession; session: WorkbenchSession; lastActiveAt: string; id: string }> = [];
    for (const stored of sessions) {
      const rangeRecord = rangesBySession.get(stored.id);
      if (!isStoredSessionActive(stored, rangeRecord)) continue;
      const session = stored.row!;
      const visibility = session.visibility;
      if (!options.includeBackground && (visibility === 'background' || visibility === 'system')) continue;
      if (options.excludeBots && isBotSessionId(session.id)) continue;
      if (filterProject && (session.project_id ?? null) !== (options.projectId ?? null)) continue;
      const lastActiveAt = laterTime(stored.lastActiveAt, session.last_active_at || session.updated_at || '');
      matched.push({ stored, session, lastActiveAt, id: session.id });
    }
    matched.sort(compareStoredSessionsDesc);
    const bounded = typeof options.limit === 'number' && options.limit >= 0 ? matched.slice(0, options.limit) : matched;
    const out: LocalStoreStoredSession[] = [];
    for (const entry of bounded) {
      const { preview, summary: summaryMessage } = await latestMessagesIn(tx, entry.id, entry.stored.chrome);
      const summaryRow = summaryMessage ?? preview;
      const latestAt = summaryRow ? (summaryRow.delivered_at || summaryRow.created_at || '') : '';
      out.push({
        session: entry.session,
        lastActiveAt: laterTime(entry.lastActiveAt, latestAt),
        canChat: entry.stored.chrome?.can_chat === true,
        latestPreviewMessage: preview,
        latestSummaryMessage: summaryMessage,
        summary: summaryRow ? summaryForRow(summaryRow, reader) : null,
      });
    }
    return out;
  }).then((rows) => rows ?? []);
}

/** Run a read for the reader this document names, and only while the store is
 *  theirs, not hidden pending visibility verification, and no sign-out has
 *  happened since; null otherwise. An answer that lands after the reader
 *  changed is dropped too. */
async function readAsReader<T>(
  stores: readonly string[],
  work: (tx: IDBTransaction, meta: Meta) => Promise<T | null>,
): Promise<T | null> {
  const reader = getLocalSnapshotPrincipal();
  if (!reader || isLocalStoreHidden(reader) || !(await claimFor(reader))) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const result = await transact('readonly', [META, ...stores], async (tx) => {
    const meta = await getMeta(tx);
    if (
      !meta
      || meta.reader !== reader
      || meta.hiddenUntilVerified === true
      || meta.signOutGeneration !== readSignOutGeneration()
    ) {
      return null;
    }
    return work(tx, meta);
  });
  if (result == null || getLocalSnapshotPrincipal() !== reader || isLocalStoreHidden(reader)) return null;
  return result;
}

// ---------------------------------------------------------------------------
// Phase 2 sync store primitives (sealed cursors, visibility & policy checks)

export type SyncEnvelope = {
  reader: string;
  instance_role?: string | null;
  incarnation: string;
  access_digest?: string | null;
};

export type SyncSessionChange =
  | {
    session_id: string;
    op: 'upsert';
    session: WorkbenchSession;
    role?: string | null;
    details_hidden?: boolean;
  }
  | {
    session_id: string;
    op: 'remove';
    reason?: string;
  };

export type SyncSessionsPayload = SyncEnvelope & {
  reset?: boolean;
  has_more?: boolean;
  next_cursor?: string | null;
  resume_cursor?: string | null;
  snapshot_after?: string | null;
  changes?: SyncSessionChange[];
};

export type SyncMessageChange =
  | { message_id: string; op: 'upsert'; message: WorkbenchMessage }
  | { message_id: string; op: 'remove' };

export type SyncRoomChangesPayload = SyncEnvelope & {
  session_id?: string;
  reset?: boolean;
  details_hidden?: boolean;
  has_more?: boolean;
  next_cursor?: string | null;
  changes?: SyncMessageChange[];
};

export type SyncRoomAccessPolicy = {
  role: string;
  details_hidden: boolean;
};

export type SyncVisiblePayload = SyncEnvelope & {
  session_ids: string[];
  room_access?: Record<string, SyncRoomAccessPolicy>;
};

export type LocalStoreSyncState = {
  reader: string;
  syncEnabled: boolean;
  hiddenUntilVerified: boolean;
  incarnation: string | null;
  instanceRole: string | null | undefined;
  accessDigest: string | null;
  sessionsCursor: string | null;
  snapshotAfter: string | null;
  snapshotResumeCursor: string | null;
  heldSessionIds: string[];
  sessionCursors: Record<string, string | null>;
};

/** Delete a single room's stored transcript rows, ranges, and cursor inside an
 *  already-open readwrite transaction, leaving a `purgedAt` fence so in-flight
 *  reads started before the policy change cannot restore privileged rows. */
async function purgeRoomTranscriptInTx(
  tx: IDBTransaction,
  sessionId: string,
  now: number,
): Promise<void> {
  const messages = tx.objectStore(MESSAGES);
  const keys = await settle(messages.index(BY_SESSION).getAllKeys(sessionKeyRange(sessionId, null, null)));
  for (const key of keys) messages.delete(key);
  const tombstones = tx.objectStore(TOMBSTONES);
  const tombstoneKeys = await settle(tombstones.index(BY_SESSION).getAllKeys(IDBKeyRange.only(sessionId)));
  for (const key of tombstoneKeys) tombstones.delete(key);
  const rangesStore = tx.objectStore(RANGES);
  const current = await settle(rangesStore.get(sessionId) as IDBRequest<StoredRanges | undefined>);
  rangesStore.put({
    sessionId,
    ranges: [],
    purgedAt: Math.max(current?.purgedAt ?? 0, now),
    ...(current?.forgottenAt != null ? { forgottenAt: current.forgottenAt } : {}),
  } satisfies StoredRanges);
}

/** Forget a session completely inside an already-open readwrite transaction. */
async function forgetSessionInTx(
  tx: IDBTransaction,
  sessionId: string,
  observedAt: number,
  now: number,
): Promise<{ forgot: boolean; skippedNewer: boolean }> {
  const sessions = tx.objectStore(SESSIONS);
  const existing = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
  if (existing && existing.observedAt > observedAt) return { forgot: false, skippedNewer: true };
  const messages = tx.objectStore(MESSAGES);
  const keys = await settle(messages.index(BY_SESSION).getAllKeys(sessionKeyRange(sessionId, null, null)));
  for (const key of keys) messages.delete(key);
  const tombstones = tx.objectStore(TOMBSTONES);
  const tombstoneKeys = await settle(tombstones.index(BY_SESSION).getAllKeys(IDBKeyRange.only(sessionId)));
  for (const key of tombstoneKeys) tombstones.delete(key);
  tx.objectStore(RANGES).put({ sessionId, ranges: [], forgottenAt: now } satisfies StoredRanges);
  sessions.delete(sessionId);
  return { forgot: true, skippedNewer: false };
}

/** Reset every cursor and mark every range unverified inside an open readwrite
 *  transaction (LSYNC-015: incarnation rotation or backup restore). */
async function resetAllCursorsAndRanges(
  tx: IDBTransaction,
  meta: Meta,
  nextIncarnation: string | null,
): Promise<void> {
  const [sessions, rangeRecords] = await Promise.all([
    settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>),
    settle(tx.objectStore(RANGES).getAll() as IDBRequest<StoredRanges[]>),
  ]);
  const sessionsStore = tx.objectStore(SESSIONS);
  for (const stored of sessions) {
    if (stored.syncCursor != null || stored.syncedStreamToken != null) {
      sessionsStore.put({ ...stored, syncCursor: null, syncedStreamToken: null } satisfies StoredSession);
    }
  }
  const rangesStore = tx.objectStore(RANGES);
  for (const record of rangeRecords) {
    if (record.ranges.length > 0) {
      rangesStore.put({
        ...record,
        ranges: markRangesUnverified(record.ranges),
      } satisfies StoredRanges);
    }
  }
  putMeta(tx, {
    ...meta,
    incarnation: nextIncarnation,
    sessionsCursor: null,
    snapshotAfter: null,
    snapshotResumeCursor: null,
  });
}

function instanceRoleChanged(stored: string | null | undefined, incoming: string | null | undefined): boolean {
  if (stored === undefined || incoming === undefined) return false;
  return stored !== incoming;
}

/** Whether a room's stored transcript rows must be purged because its policy
 *  (role or `details_hidden`) differs from what those rows were cached under.
 *  Falls back to `chrome.details_hidden` / `chrome.can_chat` when `roomRole` or
 *  `detailsHidden` has not been recorded by sync yet (first visibility check). */
function roomPolicyChanged(
  existing: StoredSession | undefined,
  incomingRole: string | null | undefined,
  incomingDetailsHidden: boolean | undefined,
): boolean {
  if (!existing) return false;
  const baselineDetails = existing.detailsHidden ?? existing.chrome?.details_hidden;
  if (incomingDetailsHidden !== undefined) {
    if (baselineDetails !== undefined && baselineDetails !== incomingDetailsHidden) return true;
    if (baselineDetails === undefined && existing.bytes > 0 && incomingDetailsHidden) return true;
  }
  if (incomingRole != null) {
    if (existing.roomRole != null) {
      if (existing.roomRole !== incomingRole) return true;
    } else if (existing.bytes > 0 && incomingRole === 'viewer' && existing.chrome?.can_chat !== false) {
      return true;
    }
  }
  return false;
}

export type LocalStoreRoomSyncState = {
  reader: string;
  hiddenUntilVerified: boolean;
  syncCursor: string | null;
};

/** Single-key room sync state lookup (used on `turn.end`, chat open, and room
 *  pulls so we never scan every stored session/range record). */
export async function readLocalStoreRoomSyncState(sessionId: string): Promise<LocalStoreRoomSyncState | null> {
  const reader = getLocalSnapshotPrincipal();
  if (!reader || !(await claimFor(reader))) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const result = await transact('readonly', [META, SESSIONS, RANGES], async (tx): Promise<LocalStoreRoomSyncState | null> => {
    const meta = await getMeta(tx);
    if (!meta || meta.reader !== reader || meta.signOutGeneration !== readSignOutGeneration()) return null;
    const [stored, rangeRecord] = await Promise.all([
      settle(tx.objectStore(SESSIONS).get(sessionId) as IDBRequest<StoredSession | undefined>),
      settle(tx.objectStore(RANGES).get(sessionId) as IDBRequest<StoredRanges | undefined>),
    ]);
    const forgotten = stored && rangeRecord?.forgottenAt != null && rangeRecord.forgottenAt >= stored.observedAt;
    return {
      reader,
      hiddenUntilVerified: meta.hiddenUntilVerified === true || isLocalStoreHidden(reader),
      syncCursor: stored && !forgotten ? (stored.syncCursor ?? null) : null,
    };
  });
  if (result == null || getLocalSnapshotPrincipal() !== reader) return null;
  return result;
}

/** Read current sync cursors and held session IDs for the active reader, even
 *  while the store is hidden pending visibility verification (D7/D8). */
export async function readLocalStoreSyncState(): Promise<LocalStoreSyncState | null> {
  const reader = getLocalSnapshotPrincipal();
  if (!reader || !(await claimFor(reader))) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const result = await transact('readonly', [META, SESSIONS, RANGES], async (tx): Promise<LocalStoreSyncState | null> => {
    const meta = await getMeta(tx);
    if (!meta || meta.reader !== reader || meta.signOutGeneration !== readSignOutGeneration()) return null;
    const [sessions, rangeRecords] = await Promise.all([
      settle(tx.objectStore(SESSIONS).getAll() as IDBRequest<StoredSession[]>),
      settle(tx.objectStore(RANGES).getAll() as IDBRequest<StoredRanges[]>),
    ]);
    const rangesBySession = new Map(rangeRecords.map((record) => [record.sessionId, record]));
    const heldSessionIds: string[] = [];
    const sessionCursors: Record<string, string | null> = {};
    for (const stored of sessions) {
      const rangeRecord = rangesBySession.get(stored.id);
      if (rangeRecord?.forgottenAt != null && rangeRecord.forgottenAt >= stored.observedAt) continue;
      heldSessionIds.push(stored.id);
      sessionCursors[stored.id] = stored.syncCursor ?? null;
    }
    return {
      reader,
      syncEnabled: meta.syncEnabled === true,
      hiddenUntilVerified: meta.hiddenUntilVerified === true || isLocalStoreHidden(reader),
      incarnation: meta.incarnation ?? null,
      instanceRole: meta.instanceRole,
      accessDigest: meta.accessDigest ?? null,
      sessionsCursor: meta.sessionsCursor ?? null,
      snapshotAfter: meta.snapshotAfter ?? null,
      snapshotResumeCursor: meta.snapshotResumeCursor ?? null,
      heldSessionIds,
      sessionCursors,
    };
  });
  if (result == null || getLocalSnapshotPrincipal() !== reader) return null;
  return result;
}

export type ApplySyncSessionsResult = {
  wiped: boolean;
  reset: boolean;
  accessDigestChanged: boolean;
  upsertedIds: string[];
  removedIds: string[];
};

/** Apply one `GET /api/sync/sessions` response under reader, role, and incarnation fences. */
export async function applyLocalStoreSyncSessions(
  ticket: LocalStoreTicket,
  payload: SyncSessionsPayload,
): Promise<ApplySyncSessionsResult | null> {
  const writer = await writerFor(ticket);
  if (!writer) return null;
  // LSYNC-009: refuse any sync response naming another reader.
  if (!payload.reader || payload.reader !== writer.reader) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const now = Date.now();
  const droppedIds: string[] = [];
  const touchedIds: string[] = [];
  let needWipe = false;

  const outcome = await transact('readwrite', ALL_STORES, async (tx): Promise<ApplySyncSessionsResult | null> => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return null;
    const meta = (await getMeta(tx))!;
    if (instanceRoleChanged(meta.instanceRole, payload.instance_role)) {
      needWipe = true;
      return { wiped: true, reset: false, accessDigestChanged: true, upsertedIds: [], removedIds: [] };
    }
    const incarnationChanged = Boolean(
      meta.incarnation && payload.incarnation && meta.incarnation !== payload.incarnation,
    );
    const digestChanged = Boolean(
      meta.accessDigest && payload.access_digest && meta.accessDigest !== payload.access_digest,
    );
    if (payload.reset === true || incarnationChanged) {
      await resetAllCursorsAndRanges(tx, meta, payload.incarnation || meta.incarnation || null);
      const updatedMeta = (await getMeta(tx))!;
      putMeta(tx, {
        ...updatedMeta,
        syncEnabled: true,
        ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
        ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      });
      return { wiped: false, reset: true, accessDigestChanged: digestChanged, upsertedIds: [], removedIds: [] };
    }

    const upsertedIds: string[] = [];
    const removedIds: string[] = [];
    const sessionsStore = tx.objectStore(SESSIONS);
    for (const change of payload.changes ?? []) {
      if (change.op === 'remove') {
        const { forgot } = await forgetSessionInTx(tx, change.session_id, ticket.observedAt, now);
        if (forgot) {
          removedIds.push(change.session_id);
          droppedIds.push(change.session_id);
        }
        continue;
      }
      if (change.op === 'upsert' && change.session) {
        const sid = change.session_id;
        const rangeRecord = await settle(tx.objectStore(RANGES).get(sid) as IDBRequest<StoredRanges | undefined>);
        if (rangeRecord?.forgottenAt != null && rangeRecord.forgottenAt >= ticket.observedAt) continue;
        const existing = await settle(sessionsStore.get(sid) as IDBRequest<StoredSession | undefined>);
        const policyChanged = roomPolicyChanged(existing, change.role, change.details_hidden);
        if (policyChanged) {
          await purgeRoomTranscriptInTx(tx, sid, now);
          if (existing) {
            sessionsStore.put({
              ...existing,
              bytes: 0,
              syncCursor: null,
              syncedStreamToken: null,
              ...(existing.chrome && change.details_hidden !== undefined
                ? { chrome: { ...existing.chrome, details_hidden: change.details_hidden } }
                : {}),
            } satisfies StoredSession);
          }
          droppedIds.push(sid);
        }
        await putSession(
          tx,
          change.session,
          ticket.observedAt,
          now,
          undefined,
          undefined,
          policyChanged ? null : undefined,
          {
            ...(change.role !== undefined ? { roomRole: change.role } : {}),
            ...(change.details_hidden !== undefined ? { detailsHidden: change.details_hidden } : {}),
          },
          policyChanged ? null : undefined,
        );
        upsertedIds.push(sid);
        touchedIds.push(sid);
      }
    }

    const isSnapshot = 'snapshot_after' in payload || 'resume_cursor' in payload;
    let sessionsCursor = meta.sessionsCursor ?? null;
    let snapshotAfter = meta.snapshotAfter ?? null;
    let snapshotResumeCursor = meta.snapshotResumeCursor ?? null;
    if (isSnapshot) {
      if (payload.has_more) {
        snapshotAfter = payload.snapshot_after ?? null;
        snapshotResumeCursor = payload.resume_cursor ?? snapshotResumeCursor;
      } else {
        sessionsCursor = payload.next_cursor ?? payload.resume_cursor ?? sessionsCursor;
        snapshotAfter = null;
        snapshotResumeCursor = null;
      }
    } else if (typeof payload.next_cursor === 'string' && payload.next_cursor) {
      sessionsCursor = payload.next_cursor;
    }

    putMeta(tx, {
      ...meta,
      syncEnabled: true,
      incarnation: payload.incarnation || meta.incarnation || null,
      ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
      // Do not overwrite `accessDigest` when it changed: let `/visible` confirm
      // and clear the session cursor so a failed check still retries on the old digest.
      ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      sessionsCursor,
      snapshotAfter,
      snapshotResumeCursor,
    });
    return { wiped: false, reset: false, accessDigestChanged: digestChanged, upsertedIds, removedIds };
  });

  if (needWipe) {
    await wipe(writer.reader);
    return { wiped: true, reset: false, accessDigestChanged: true, upsertedIds: [], removedIds: [] };
  }
  if (!outcome) return null;
  setLocalStoreSyncEnabledMirror(writer.reader);
  if (droppedIds.length > 0) broadcastHotDrops(droppedIds);
  for (const id of touchedIds) refreshHot(id);
  return outcome;
}

export type ApplyRoomChangesResult = {
  wiped: boolean;
  reset: boolean;
  accessDigestChanged: boolean;
  changedIds: string[];
  maxPulledKey: OrderKey | null;
};

/** Apply one `GET /api/sessions/:id/changes` response under P1, reader, role,
 *  and per-room `details_hidden` fences. */
export async function applyLocalStoreRoomChanges(
  ticket: LocalStoreTicket,
  sessionId: string,
  payload: SyncRoomChangesPayload,
  { carryMaxPulledKey = null }: { carryMaxPulledKey?: OrderKey | null } = {},
): Promise<ApplyRoomChangesResult | null> {
  const writer = await writerFor(ticket);
  if (!writer) return null;
  // LSYNC-009: refuse any sync response naming another reader.
  if (!payload.reader || payload.reader !== writer.reader) return null;
  if (payload.session_id && payload.session_id !== sessionId) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const now = Date.now();
  let needWipe = false;
  let dropFromHot = false;

  const outcome = await transact('readwrite', ALL_STORES, async (tx): Promise<ApplyRoomChangesResult | null> => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return null;
    const meta = (await getMeta(tx))!;
    if (instanceRoleChanged(meta.instanceRole, payload.instance_role)) {
      needWipe = true;
      return { wiped: true, reset: false, accessDigestChanged: true, changedIds: [], maxPulledKey: null };
    }
    const incarnationChanged = Boolean(
      meta.incarnation && payload.incarnation && meta.incarnation !== payload.incarnation,
    );
    const digestChanged = Boolean(
      meta.accessDigest && payload.access_digest && meta.accessDigest !== payload.access_digest,
    );
    if (incarnationChanged) {
      await resetAllCursorsAndRanges(tx, meta, payload.incarnation || meta.incarnation || null);
      const updatedMeta = (await getMeta(tx))!;
      putMeta(tx, {
        ...updatedMeta,
        syncEnabled: true,
        ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
        ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      });
      return { wiped: false, reset: true, accessDigestChanged: digestChanged, changedIds: [], maxPulledKey: null };
    }

    const rangesStore = tx.objectStore(RANGES);
    const currentRanges = await settle(rangesStore.get(sessionId) as IDBRequest<StoredRanges | undefined>);
    if (currentRanges?.forgottenAt != null && currentRanges.forgottenAt >= ticket.observedAt) {
      return { wiped: false, reset: false, accessDigestChanged: digestChanged, changedIds: [], maxPulledKey: carryMaxPulledKey };
    }
    if (currentRanges?.purgedAt != null && currentRanges.purgedAt >= ticket.observedAt) {
      return { wiped: false, reset: false, accessDigestChanged: digestChanged, changedIds: [], maxPulledKey: carryMaxPulledKey };
    }

    const sessionsStore = tx.objectStore(SESSIONS);
    const storedSession = await settle(sessionsStore.get(sessionId) as IDBRequest<StoredSession | undefined>);
    const detailsFlipped = roomPolicyChanged(storedSession, undefined, payload.details_hidden);

    if (detailsFlipped) {
      await purgeRoomTranscriptInTx(tx, sessionId, now);
      if (storedSession) {
        sessionsStore.put({
          ...storedSession,
          bytes: 0,
          syncCursor: null,
          cursorAtTail: false,
          syncedStreamToken: null,
          detailsHidden: payload.details_hidden,
          ...(storedSession.chrome ? { chrome: { ...storedSession.chrome, details_hidden: payload.details_hidden } } : {}),
        } satisfies StoredSession);
      }
      dropFromHot = true;
      putMeta(tx, {
        ...meta,
        syncEnabled: true,
        incarnation: payload.incarnation || meta.incarnation || null,
        ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
        ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      });
      return { wiped: false, reset: true, accessDigestChanged: digestChanged, changedIds: [], maxPulledKey: null };
    }

    if (payload.reset === true) {
      // LSYNC-010: cursor below retention floor or history rewrite -> mark ranges
      // unverified and drop room cursor without wiping the whole store.
      if (currentRanges && currentRanges.ranges.length > 0) {
        rangesStore.put({
          ...currentRanges,
          ranges: markRangesUnverified(currentRanges.ranges),
        } satisfies StoredRanges);
      }
      if (storedSession) {
        sessionsStore.put({
          ...storedSession,
          syncCursor: null,
          cursorAtTail: false,
          syncedStreamToken: null,
        } satisfies StoredSession);
      }
      putMeta(tx, {
        ...meta,
        syncEnabled: true,
        incarnation: payload.incarnation || meta.incarnation || null,
        ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
        ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      });
      return { wiped: false, reset: true, accessDigestChanged: digestChanged, changedIds: [], maxPulledKey: null };
    }

    const write: RowWrite = { tx, sessionDelta: new Map(), activeAt: new Map() };
    const messagesStore = tx.objectStore(MESSAGES);
    const tombstonesStore = tx.objectStore(TOMBSTONES);
    const watermarks = (currentRanges?.watermarks ?? []).filter(
      (mark) => now - mark.observedAt <= LOCAL_STORE_MAX_ANSWER_AGE_MS,
    );
    const changedIds: string[] = [];
    let skippedAnyChange = false;
    let maxPulledKey: OrderKey | null = carryMaxPulledKey;

    for (const change of payload.changes ?? []) {
      if (change.op === 'remove') {
        const existing = await settle(messagesStore.get(change.message_id) as IDBRequest<StoredMessage | undefined>);
        if (existing && existing.observedAt > ticket.observedAt) {
          skippedAnyChange = true;
          continue;
        }
        if (existing) {
          messagesStore.delete(change.message_id);
          write.sessionDelta.set(existing.sessionId, (write.sessionDelta.get(existing.sessionId) ?? 0) - existing.bytes);
        }
        tombstonesStore.put({ id: change.message_id, sessionId, observedAt: ticket.observedAt } satisfies Tombstone);
        changedIds.push(change.message_id);
        continue;
      }
      if (change.op === 'upsert' && isRow(change.message) && isStoredTranscriptRow(change.message)) {
        const [existing, tombstone] = await Promise.all([
          settle(messagesStore.get(change.message.id) as IDBRequest<StoredMessage | undefined>),
          settle(tombstonesStore.get(change.message.id) as IDBRequest<Tombstone | undefined>),
        ]);
        const applied = applyPutRow(
          write,
          change.message,
          sessionId,
          ticket.observedAt,
          watermarks,
          existing,
          tombstone,
        );
        if (applied.written) {
          changedIds.push(change.message.id);
          const key = orderKeyOf(change.message);
          if (!maxPulledKey || compareKeys(key, maxPulledKey) > 0) maxPulledKey = key;
        } else {
          skippedAnyChange = true;
        }
      }
    }

    await applySessionDelta(tx, write, now);
    const streamToken = currentStreamToken();
    const pullReachedEnd = payload.has_more !== true && !skippedAnyChange;
    const canExtendTail = storedSession?.cursorAtTail === true;
    if (currentRanges && currentRanges.ranges.length > 0 && maxPulledKey) {
      const lastRange = currentRanges.ranges[currentRanges.ranges.length - 1]!;
      const aboveTail = lastRange.to !== null && compareKeys(maxPulledKey, lastRange.to) > 0;
      if (pullReachedEnd && canExtendTail) {
        const extended = extendPulledTailCoverage(currentRanges.ranges, maxPulledKey, {
          streamToken,
          streamLive: streamLive && ticket.streamToken === streamToken,
        });
        rangesStore.put({
          ...currentRanges,
          ranges: extended,
          tailGap: false,
        } satisfies StoredRanges);
      } else if (!pullReachedEnd || (!canExtendTail && aboveTail)) {
        // Pulled rows exist past the tail while more pages remain, a change was
        // skipped, or the cursor was not established at the tail: keep tailGap set.
        rangesStore.put({
          ...currentRanges,
          tailGap: true,
        } satisfies StoredRanges);
      }
    }

    const afterDelta = await settle(sessionsStore.get(sessionId) as IDBRequest<StoredSession | undefined>);
    if (afterDelta) {
      const canAdvanceCursor = !skippedAnyChange && typeof payload.next_cursor === 'string' && Boolean(payload.next_cursor);
      const nextSyncedToken = pullReachedEnd && streamLive && ticket.streamToken === streamToken
        ? streamToken
        : afterDelta.syncedStreamToken;
      sessionsStore.put({
        ...afterDelta,
        ...(canAdvanceCursor ? { syncCursor: payload.next_cursor } : {}),
        ...(nextSyncedToken !== undefined ? { syncedStreamToken: nextSyncedToken } : {}),
        ...(payload.details_hidden !== undefined ? { detailsHidden: payload.details_hidden } : {}),
      } satisfies StoredSession);
    }
    putMeta(tx, {
      ...meta,
      syncEnabled: true,
      incarnation: payload.incarnation || meta.incarnation || null,
      ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
      ...(!digestChanged && payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
    });
    return { wiped: false, reset: false, accessDigestChanged: digestChanged, changedIds, maxPulledKey };
  });

  if (needWipe) {
    await wipe(writer.reader);
    return { wiped: true, reset: false, accessDigestChanged: true, changedIds: [], maxPulledKey: null };
  }
  if (!outcome) return null;
  setLocalStoreSyncEnabledMirror(writer.reader);
  if (dropFromHot) {
    broadcastHotDrops([sessionId]);
  } else {
    refreshHot(sessionId);
  }
  scheduleBudgetCheck();
  return outcome;
}

export type ApplyVisibilityResult = {
  wiped: boolean;
  incarnationChanged: boolean;
  accessDigestChanged: boolean;
  skippedForget: boolean;
  removedIds: string[];
  invalidatedIds: string[];
};

/** Apply one `POST /api/sync/visible` batch response:
 *  - Refuses mismatched `reader` (LSYNC-009).
 *  - Wipes whole store if `instance_role` changed in either direction.
 *  - Deletes every held session in `checkedIds` omitted from `session_ids` (LSYNC-002/003/004).
 *  - Purges transcript rows (with a `purgedAt` fence) for any visible room whose
 *    `role` or `details_hidden` changed (using `chrome.details_hidden` as baseline).
 *  - Never finalizes/unhides if any forget was skipped due to a concurrent write.
 *  - When `finalize` is true, clears `hot`, clears `hiddenUntilVerified`, and refills `hot` (D7/D8). */
export async function applyLocalStoreVisibility(
  ticket: LocalStoreTicket,
  checkedIds: readonly string[],
  payload: SyncVisiblePayload,
  { finalize = true }: { finalize?: boolean } = {},
): Promise<ApplyVisibilityResult | null> {
  const writer = await writerFor(ticket);
  if (!writer) return null;
  // LSYNC-009: refuse any sync response naming another reader.
  if (!payload.reader || payload.reader !== writer.reader) return null;
  if (pendingStreamRows.size > 0 || inFlightStreamFlush) await flushStreamRows();
  const now = Date.now();
  const visibleSet = new Set(Array.isArray(payload.session_ids) ? payload.session_ids : []);
  const roomAccess = payload.room_access ?? {};
  const droppedIds: string[] = [];
  let needWipe = false;

  const outcome = await transact('readwrite', ALL_STORES, async (tx): Promise<ApplyVisibilityResult | null> => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return null;
    const meta = (await getMeta(tx))!;
    if (instanceRoleChanged(meta.instanceRole, payload.instance_role)) {
      needWipe = true;
      return {
        wiped: true,
        incarnationChanged: false,
        accessDigestChanged: true,
        skippedForget: false,
        removedIds: [],
        invalidatedIds: [],
      };
    }

    const incarnationChanged = Boolean(
      meta.incarnation && payload.incarnation && meta.incarnation !== payload.incarnation,
    );
    if (incarnationChanged) {
      await resetAllCursorsAndRanges(tx, meta, payload.incarnation || meta.incarnation || null);
    }

    const digestChanged = Boolean(
      meta.accessDigest && payload.access_digest && meta.accessDigest !== payload.access_digest,
    );
    const removedIds: string[] = [];
    const invalidatedIds: string[] = [];
    let skippedForget = false;
    const sessionsStore = tx.objectStore(SESSIONS);

    for (const sid of checkedIds) {
      if (!visibleSet.has(sid)) {
        const { forgot, skippedNewer } = await forgetSessionInTx(tx, sid, ticket.observedAt, now);
        if (skippedNewer) skippedForget = true;
        if (forgot) {
          removedIds.push(sid);
          droppedIds.push(sid);
        }
        continue;
      }
      const policy = roomAccess[sid];
      if (!policy) continue;
      const existing = await settle(sessionsStore.get(sid) as IDBRequest<StoredSession | undefined>);
      if (!existing) continue;
      if (roomPolicyChanged(existing, policy.role, policy.details_hidden)) {
        await purgeRoomTranscriptInTx(tx, sid, now);
        sessionsStore.put({
          ...existing,
          bytes: 0,
          syncCursor: null,
          syncedStreamToken: null,
          roomRole: policy.role,
          detailsHidden: policy.details_hidden,
          ...(existing.chrome ? { chrome: { ...existing.chrome, details_hidden: policy.details_hidden } } : {}),
        } satisfies StoredSession);
        invalidatedIds.push(sid);
        droppedIds.push(sid);
      } else if (existing.roomRole !== policy.role || existing.detailsHidden !== policy.details_hidden) {
        sessionsStore.put({
          ...existing,
          roomRole: policy.role,
          detailsHidden: policy.details_hidden,
        } satisfies StoredSession);
      }
    }

    const shouldFinalize = finalize && !skippedForget;
    const currentMeta = (await getMeta(tx))!;
    const nextMeta: Meta = {
      ...currentMeta,
      syncEnabled: true,
      incarnation: payload.incarnation || currentMeta.incarnation || null,
      ...(payload.instance_role !== undefined ? { instanceRole: payload.instance_role } : {}),
      ...(payload.access_digest !== undefined ? { accessDigest: payload.access_digest } : {}),
      // On digest change, clear session cursor so snapshot re-enumeration picks up newly granted rooms (LSYNC-014).
      ...(digestChanged ? { sessionsCursor: null, snapshotAfter: null, snapshotResumeCursor: null } : {}),
      ...(shouldFinalize ? { hiddenUntilVerified: false } : {}),
    };
    putMeta(tx, nextMeta);
    return {
      wiped: false,
      incarnationChanged,
      accessDigestChanged: digestChanged,
      skippedForget,
      removedIds,
      invalidatedIds,
    };
  });

  if (needWipe) {
    await wipe(writer.reader);
    return {
      wiped: true,
      incarnationChanged: false,
      accessDigestChanged: true,
      skippedForget: false,
      removedIds: [],
      invalidatedIds: [],
    };
  }
  if (!outcome) return null;
  setLocalStoreSyncEnabledMirror(writer.reader);
  if (droppedIds.length > 0) broadcastHotDrops(droppedIds);
  if (finalize && !outcome.skippedForget) {
    clearHot();
    seenHotEpoch = readLocalStoreHotEpoch();
    seenHotDropToken = readLatestHotDropToken();
    setLocalStoreHiddenMirror(null);
    if (getLocalSnapshotPrincipal() === writer.reader) void fillHot(writer.reader);
  }
  return outcome;
}

/** Update stored project membership when a live `moved` event confirms the chat
 *  moved to another readable project (or null for root). Advances `patchedAt`
 *  without advancing `observedAt`, since a local hint is not a visibility proof. */
export async function applyLocalStoreSessionMoved(
  sessionId: string,
  projectId: string | null,
  scopeId: string | null,
): Promise<void> {
  const ticket = beginLocalStoreRead(sessionId);
  const writer = await writerFor(ticket);
  if (!writer) return;
  await transact('readwrite', [META, SESSIONS], async (tx) => {
    if (!(await metaAdmits(tx, writer.reader, writer.epoch))) return;
    const sessions = tx.objectStore(SESSIONS);
    const existing = await settle(sessions.get(sessionId) as IDBRequest<StoredSession | undefined>);
    if (!existing?.row || Math.max(existing.observedAt, existing.patchedAt ?? 0) > ticket.observedAt) return;
    sessions.put({
      ...existing,
      row: { ...existing.row, project_id: projectId, scope_id: scopeId },
      patchedAt: ticket.observedAt,
    } satisfies StoredSession);
  });
  refreshHot(sessionId);
}
