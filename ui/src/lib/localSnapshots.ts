// Last-known snapshots of server reads, kept in IndexedDB so a cold start can
// paint the Inbox (and later the sidebar and conversations) before the network
// answers. docs/plans/web-ui-local-cache.md owns the design; the rules that
// matter here:
//
//  * The server stays authoritative. A snapshot only fills the screen until the
//    live read lands, and the live read replaces it.
//  * Every operation is best-effort. A missing, evicted, corrupt or oversized
//    snapshot means today's behavior, so nothing here throws to a caller.
//  * Snapshots belong to one reader principal (``local`` or ``remote:<sub>``,
//    the ``author_id`` of ``/api/session``). Nothing is read or written while the
//    principal is unknown, a record written for another principal is never
//    returned, and setting a principal deletes every other principal's records.
//
// IndexedDB is per origin, and every Avibe instance has its own origin, so
// records of different instances never meet.

import {
  invalidateConfirmedHomeIdentity,
  isSameReaderOwner,
  parseOwnerKey,
  unmarkedWorkDisposition,
} from './homeIdentity';
import { createIndexedDbOpener } from './idbOpen';
import { getSafeLocalStorage } from './safeStorage';
import {
  bumpHomeVoiceSignOutGeneration,
  bumpSignOutGeneration,
  readSignOutGeneration,
} from './signOutGeneration';

const DB_NAME = 'avibe-local-snapshots';
const DB_VERSION = 1;
const STORE = 'snapshots';

/** A record larger than this (serialized, in bytes) is not worth a cold start's
 *  read; it is dropped instead of stored. */
export const LOCAL_SNAPSHOT_MAX_BYTES = 512 * 1024;

type StoredRecord = {
  id: string;
  principal: string;
  key: string;
  schema: number;
  savedAt: number;
  value: unknown;
};

let principal: string | null = null;
// The sign-out generation when ``principal`` was set. A write after any tab
// signed out (it bumps the shared generation) belongs to a reader who left.
let principalGeneration = 0;
const principalListeners = new Set<(next: string | null) => void>();

const recordId = (owner: string, key: string) => `${owner}\n${key}`;

const openDb = createIndexedDbOpener({
  name: DB_NAME,
  version: DB_VERSION,
  onUpgrade: (db) => {
    if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: 'id' });
  },
});

function settle<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function transactionDone(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

async function withStore<T>(
  mode: IDBTransactionMode,
  run: (store: IDBObjectStore) => Promise<T> | T,
): Promise<T | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(STORE, mode);
    const result = await run(tx.objectStore(STORE));
    await transactionDone(tx);
    return result;
  } catch (error) {
    if (isQuotaError(error)) await clearLocalSnapshots();
    return null;
  }
}

function isQuotaError(error: unknown): boolean {
  return error instanceof DOMException
    && (error.name === 'QuotaExceededError' || error.name === 'NS_ERROR_DOM_QUOTA_REACHED');
}

const textEncoder = new TextEncoder();

function serializedBytes(value: unknown): number | null {
  try {
    const json = JSON.stringify(value);
    return json === undefined ? null : textEncoder.encode(json).length;
  } catch {
    return null;
  }
}

/** The reader principal snapshots are stored for, or null while unknown. */
export function getLocalSnapshotPrincipal(): string | null {
  return principal;
}

export const OWNER_SCOPED_CACHE_OWNER_KEY = 'avibe.owner-cache-owner.v1';
const OWNER_SCOPED_KEYS = [
  'avibe.workbench.windows.v1',
  'avibe.pwa.last-route.v1',
] as const;
const TERMINAL_SESSION_ID_KEY = 'avibe.terminal.sessionId';
const TERMINAL_SESSION_ID_PREFIX = 'avibe.terminal.sessionId.';
const workspaceOwnerClearedListeners = new Set<() => void>();

export function subscribeWorkspaceOwnerCleared(listener: () => void): () => void {
  workspaceOwnerClearedListeners.add(listener);
  return () => {
    workspaceOwnerClearedListeners.delete(listener);
  };
}

function notifyWorkspaceOwnerCleared(): void {
  for (const listener of [...workspaceOwnerClearedListeners]) {
    try {
      listener();
    } catch {
      // One listener failing must never block remaining workspace resets.
    }
  }
}

/** Empty browser-stored workspace state whose contents are sent back to the
 *  home on reload/launch (open windows & paths, PWA last route, terminal id)
 *  when another home or another person becomes the owner, or on sign-out. */
function clearOwnerScopedServerKeys(): void {
  const storage = getSafeLocalStorage();
  if (!storage) return;
  try {
    for (const key of OWNER_SCOPED_KEYS) {
      storage.removeItem(key);
    }
    const toRemove: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (key === TERMINAL_SESSION_ID_KEY || key?.startsWith(TERMINAL_SESSION_ID_PREFIX)) {
        toRemove.push(key);
      }
    }
    for (const key of toRemove) storage.removeItem(key);
  } catch {
    // Best-effort cleanup in restricted storage contexts.
  }
}

/** Whether a document belonging to ``writerOwner`` is still allowed to persist
 *  shared workspace state (fences stale tabs after another tab switched owner). */
export function canWriteWorkspaceForOwner(writerOwner: string | null | undefined): boolean {
  if (!writerOwner) return true;
  const storage = getSafeLocalStorage();
  if (!storage) return false;
  try {
    const stored = storage.getItem(OWNER_SCOPED_CACHE_OWNER_KEY);
    return !stored || isSameReaderOwner(stored, writerOwner);
  } catch {
    return false;
  }
}

/** Reconcile persisted workspace ownership synchronously before restoring
 *  windows or routes. Returns true when another owner's workspace keys were
 *  cleared so mounted providers can drop restored state immediately. */
export function reconcileOwnerScopedServerKeys(nextOwner: string | null | undefined): boolean {
  if (!nextOwner) return false;
  const storage = getSafeLocalStorage();
  if (!storage) return false;
  let cleared = false;
  try {
    const prev = storage.getItem(OWNER_SCOPED_CACHE_OWNER_KEY);
    if (prev && !isSameReaderOwner(prev, nextOwner)) {
      clearOwnerScopedServerKeys();
      cleared = true;
    }
    storage.setItem(OWNER_SCOPED_CACHE_OWNER_KEY, nextOwner);
  } catch {
    // Best-effort cleanup.
  }
  if (cleared) notifyWorkspaceOwnerCleared();
  return cleared;
}

/** Direct fallback cleanup for `avibe-voice-takes` IndexedDB when localStorage
 *  is full and could not persist the per-home voice sign-out generation fence
 *  before the lazy voice store loaded. Removes ONLY takes belonging to
 *  `departingHomeMark` (plus legacy unmarked takes), never touching other homes. */
async function deleteHomeVoiceTakesDirectly(departingHomeMark: string): Promise<void> {
  if (typeof indexedDB === 'undefined') return;
  try {
    const db = await new Promise<IDBDatabase | null>((resolve) => {
      try {
        const req = indexedDB.open('avibe-voice-takes', 1);
        req.onupgradeneeded = () => {
          const d = req.result;
          if (!d.objectStoreNames.contains('takes')) d.createObjectStore('takes', { keyPath: 'id' });
          if (!d.objectStoreNames.contains('segments')) {
            const segs = d.createObjectStore('segments', { keyPath: 'id' });
            segs.createIndex('byTake', 'take');
          }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
        req.onblocked = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
    if (!db) return;
    try {
      if (!db.objectStoreNames.contains('takes') || !db.objectStoreNames.contains('segments')) return;
      const tx = db.transaction(['takes', 'segments'], 'readwrite');
      const takesStore = tx.objectStore('takes');
      const segsStore = tx.objectStore('segments');
      const allTakes = await settle(takesStore.getAll() as IDBRequest<Array<{ id?: string; principal?: string }>>);
      for (const take of allTakes ?? []) {
        if (!take || typeof take.id !== 'string') continue;
        const parsed = typeof take.principal === 'string' ? parseOwnerKey(take.principal) : null;
        if (parsed !== null && parsed.homeMark !== departingHomeMark) continue;
        takesStore.delete(take.id);
        const segKeys = await settle(segsStore.index('byTake').getAllKeys(take.id));
        for (const segKey of segKeys ?? []) segsStore.delete(segKey);
      }
      await transactionDone(tx);
    } finally {
      db.close();
    }
  } catch {
    // Best-effort cleanup if IndexedDB is unavailable.
  }
}

/** Called by the authorization boundary once ``/api/session`` names the reader,
 *  and with null when it no longer does. Setting a principal deletes every
 *  record that belongs to anyone else: a different person signing in on this
 *  device must never see the last person's snapshots. */
export function setLocalSnapshotPrincipal(next: string | null): void {
  const normalized = next || null;
  if (normalized === principal) return;
  principal = normalized;
  principalGeneration = readSignOutGeneration();
  if (normalized) {
    reconcileOwnerScopedServerKeys(normalized);
    void deleteOtherPrincipals(normalized);
  }
  for (const listener of principalListeners) listener(normalized);
}

export function subscribeLocalSnapshotPrincipal(listener: (next: string | null) => void): () => void {
  principalListeners.add(listener);
  return () => {
    principalListeners.delete(listener);
  };
}

function isStaleKeyForOwner(key: IDBValidKey, owner: string): boolean {
  if (typeof key !== 'string') return true;
  const nl = key.indexOf('\n');
  if (nl <= 0) return true;
  const recordOwner = key.slice(0, nl);
  if (recordOwner === owner) return false;
  const currentParsed = parseOwnerKey(owner);
  const recordParsed = parseOwnerKey(recordOwner);
  if (currentParsed) {
    // Delete another person's records inside THIS SAME home AND another
    // person's old unmarked pre-update records (matching master's sign-in cleanup);
    // never delete another home's marked records or this person's own old unmarked records.
    if (recordParsed === null) return recordOwner !== currentParsed.principal;
    return recordParsed.homeMark === currentParsed.homeMark;
  }
  // Bare/local owner: delete other bare principals; never touch another remote home's marked records.
  return recordParsed === null;
}

async function deleteOtherPrincipals(owner: string): Promise<void> {
  // Fast path on cold boot: scan only keys in a readonly transaction so we
  // never deserialize multi-MB snapshot blobs or take a readwrite lock unless
  // another principal's records are actually present.
  const staleKeys = await withStore('readonly', async (store) => {
    const keys = await settle(store.getAllKeys());
    return keys.filter((key) => isStaleKeyForOwner(key, owner));
  });
  if (!staleKeys || staleKeys.length === 0) return;
  await withStore('readwrite', async (store) => {
    const keys = await settle(store.getAllKeys());
    for (const key of keys) {
      if (isStaleKeyForOwner(key, owner)) store.delete(key);
    }
  });
}

/** The current principal's snapshot for ``key``, or null when there is none, it
 *  was written under another schema, or ``parse`` rejects it. */
export async function readLocalSnapshot<T>(
  key: string,
  schema: number,
  parse: (value: unknown) => T | null,
): Promise<T | null> {
  const owner = principal;
  if (!owner) return null;
  const epoch = clearEpoch;
  const parsedOwner = parseOwnerKey(owner);
  const legacyOwner = parsedOwner && unmarkedWorkDisposition() === 'legacy-passthrough'
    ? parsedOwner.principal
    : null;
  const record = await withStore('readonly', async (store) => {
    const exact = await settle(store.get(recordId(owner, key)) as IDBRequest<StoredRecord | undefined>);
    if (exact || !legacyOwner) return exact;
    return settle(store.get(recordId(legacyOwner, key)) as IDBRequest<StoredRecord | undefined>);
  });
  // The principal may have changed while the read was in flight, and a clear
  // that began meanwhile voids what the read found.
  if (!record || owner !== principal || epoch !== clearEpoch) return null;
  const ownerMatches = record.principal === owner || (legacyOwner !== null && record.principal === legacyOwner);
  if (!ownerMatches || record.schema !== schema) return null;
  try {
    return parse(record.value);
  } catch {
    return null;
  }
}

/** The current principal's snapshots whose key starts with ``prefix``, by key, in
 *  one read. Only the matching records are read (by key), never the whole store,
 *  whose records can be half a megabyte each. Like ``readLocalSnapshot``, a record
 *  of another schema or one ``parse`` rejects is left out. */
export async function readLocalSnapshotsWithPrefix<T>(
  prefix: string,
  schema: number,
  parse: (value: unknown) => T | null,
): Promise<Map<string, T>> {
  const found = new Map<string, T>();
  const owner = principal;
  if (!owner) return found;
  const epoch = clearEpoch;
  const parsedOwner = parseOwnerKey(owner);
  const legacyOwner = parsedOwner && unmarkedWorkDisposition() === 'legacy-passthrough'
    ? parsedOwner.principal
    : null;
  const idPrefix = recordId(owner, prefix);
  const legacyIdPrefix = legacyOwner ? recordId(legacyOwner, prefix) : null;
  const records = await withStore('readonly', async (store) => {
    const ids = await settle(store.getAllKeys());
    const matching = ids.filter(
      (id): id is string =>
        typeof id === 'string' && (id.startsWith(idPrefix) || (legacyIdPrefix !== null && id.startsWith(legacyIdPrefix))),
    );
    return Promise.all(matching.map((id) => settle(store.get(id) as IDBRequest<StoredRecord | undefined>)));
  });
  if (!records || owner !== principal || epoch !== clearEpoch) return found;
  // Pass 1: legacy unmarked fallback (only when policy allows), Pass 2: marked records win.
  const ordered = [
    ...records.filter((r) => r && legacyOwner !== null && r.principal === legacyOwner),
    ...records.filter((r) => r && r.principal === owner),
  ];
  for (const record of ordered) {
    if (!record || record.schema !== schema) continue;
    try {
      const value = parse(record.value);
      if (value !== null) found.set(record.key, value);
    } catch {
      // An unreadable record is a missing one.
    }
  }
  return found;
}

/** Store ``value`` as the current principal's snapshot for ``key``. A value too
 *  large to be worth a cold-start read deletes the stale record instead. */
export async function writeLocalSnapshot(key: string, schema: number, value: unknown): Promise<void> {
  const owner = principal;
  if (!owner || principalGeneration !== readSignOutGeneration()) return;
  const bytes = serializedBytes(value);
  await withStore('readwrite', (store) => {
    if (owner !== principal || principalGeneration !== readSignOutGeneration()) return;
    if (bytes === null || bytes > LOCAL_SNAPSHOT_MAX_BYTES) {
      store.delete(recordId(owner, key));
      return;
    }
    const record: StoredRecord = { id: recordId(owner, key), principal: owner, key, schema, savedAt: Date.now(), value };
    store.put(record);
  });
}

/** Stop storing for the current reader, then delete every snapshot. Sign-out and
 *  revocation use this: a write still scheduled for the reader (a debounce timer,
 *  a page being hidden) must not put back what was just removed. */
export async function forgetLocalSnapshots(): Promise<void> {
  // Capture the departing owner BEFORE clearing confirmed identity / principal
  // so forget listeners (e.g. sessionDraftPersistence.discardAll) know which
  // home+person's marked drafts to remove without touching other homes' data.
  const departingOwner = principal;
  const departingParsed = parseOwnerKey(departingOwner);
  // Every tab's pending writes were captured under the old generation. Tag the
  // bump with the departing homeMark so open tabs of OTHER homes on the same
  // browser origin do not delete their own marked drafts on cross-tab sign-out.
  bumpSignOutGeneration(departingParsed?.homeMark ?? null);
  // Advance the departing home's voice sign-out generation here (always loaded)
  // so signing out on a non-chat page before the lazy voice store loads still
  // invalidates that home's retained audio without touching other homes.
  const voiceFencePersisted = departingParsed
    ? bumpHomeVoiceSignOutGeneration(departingParsed.homeMark).persisted
    : true;
  if (!voiceFencePersisted && departingParsed && typeof BroadcastChannel !== 'undefined') {
    // When full localStorage rejects creating the per-home generation key, notify
    // any already-loaded voiceTakeStore in other tabs directly over BroadcastChannel.
    try {
      const bc = new BroadcastChannel('avibe-voice-takes');
      bc.postMessage({ type: 'home-sign-out', homeMark: departingParsed.homeMark });
      bc.close();
    } catch {
      // Best-effort cross-tab broadcast; global sign-out storage event also fences.
    }
  }
  clearOwnerScopedServerKeys();
  notifyWorkspaceOwnerCleared();
  try {
    getSafeLocalStorage()?.removeItem(OWNER_SCOPED_CACHE_OWNER_KEY);
  } catch {
    // Best-effort cleanup.
  }
  invalidateConfirmedHomeIdentity();
  setLocalSnapshotPrincipal(null);
  for (const listener of [...forgetListeners]) {
    try {
      listener(departingOwner);
    } catch {
      // One store failing to let go must not keep the others from doing so.
    }
  }
  await Promise.all([
    clearLocalSnapshots(),
    !voiceFencePersisted && departingParsed
      ? deleteHomeVoiceTakesDirectly(departingParsed.homeMark)
      : Promise.resolve(),
  ]);
}

// Stores that hold a reader's own unsent input (drafts) are not emptied by an
// ordinary whole-store clear, which a quota failure or an access change also
// runs. They let go only when the reader is forgotten, here.
const forgetListeners = new Set<(departingOwner: string | null) => void>();

/** Called synchronously each time the reader is forgotten (sign-out,
 *  revocation), before anything is awaited. */
export function subscribeLocalSnapshotForget(listener: (departingOwner: string | null) => void): () => void {
  forgetListeners.add(listener);
  return () => {
    forgetListeners.delete(listener);
  };
}

/** Delete every snapshot, and everything stored beside them for this reader
 *  (``registerLocalSnapshotClearHook``). Used when an authorization change voids
 *  what was cached, and when storage runs out of quota. Resolves once all of it
 *  is gone, so sign-out can wait for it before navigating away. */
export async function clearLocalSnapshots(): Promise<void> {
  clearEpoch += 1;
  for (const listener of epochListeners) listener();
  await Promise.all([clearSnapshotStore(), ...[...clearHooks].map((hook) => hook().catch(() => {}))]);
}

async function clearSnapshotStore(): Promise<void> {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORE, 'readwrite');
    tx.objectStore(STORE).clear();
    await transactionDone(tx);
  } catch {
    // Nothing more can be done; a later write overwrites what is left.
  }
}

// Stores that keep the same reader's data elsewhere (the local message store)
// and must be emptied whenever these snapshots are.
const clearHooks = new Set<() => Promise<void>>();

/** Run ``hook`` on every whole-store clear, and wait for it. */
export function registerLocalSnapshotClearHook(hook: () => Promise<void>): void {
  clearHooks.add(hook);
}

// Advanced by every whole-store clear (an authorization change, sign-out,
// revocation, a quota failure). A writer that holds data read before a clear
// compares the value it noted then with the current one, so a write it still
// has scheduled cannot put back what the clear removed.
let clearEpoch = 0;
const epochListeners = new Set<() => void>();

/** The number of whole-store clears so far in this document. */
export function getLocalSnapshotEpoch(): number {
  return clearEpoch;
}

/** Called on every whole-store clear: what was painted from the store is void
 *  too, whoever still shows it. */
export function subscribeLocalSnapshotEpoch(listener: () => void): () => void {
  epochListeners.add(listener);
  return () => {
    epochListeners.delete(listener);
  };
}

/** Delete ``key`` for every reader. Used when the server says the record's
 *  subject is gone or no longer visible, which holds whoever stored it. */
export async function deleteLocalSnapshot(key: string): Promise<void> {
  await withStore('readwrite', async (store) => {
    const ids = await settle(store.getAllKeys());
    for (const id of ids) {
      if (typeof id === 'string' && id.endsWith(`\n${key}`)) store.delete(id);
    }
  });
}

/** Keep at most ``keep`` records whose key starts with ``prefix``, the most
 *  recently saved. Only the keys are read until there is something to evict:
 *  the records themselves can be half a megabyte each. Evicting then goes down
 *  to ``keep - slack``, so a store at its cap pays for that full read once every
 *  ``slack + 1`` additions rather than on each one. */
export async function pruneLocalSnapshots(prefix: string, keep: number, { slack = 0 }: { slack?: number } = {}): Promise<void> {
  await withStore('readwrite', async (store) => {
    const ids = await settle(store.getAllKeys());
    const matchingIds = ids.filter((id) => typeof id === 'string' && id.slice(id.indexOf('\n') + 1).startsWith(prefix));
    if (matchingIds.length <= keep) return;
    const records = await settle(store.getAll() as IDBRequest<StoredRecord[]>);
    const matching = records
      .filter((record) => typeof record.key === 'string' && record.key.startsWith(prefix))
      .sort((a, b) => (b.savedAt ?? 0) - (a.savedAt ?? 0));
    for (const record of matching.slice(Math.max(0, keep - slack))) store.delete(record.id);
  });
}
