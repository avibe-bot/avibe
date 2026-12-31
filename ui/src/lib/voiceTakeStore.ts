// Voice takes kept on this device until their words land (docs/plans/voice-input-reliability.md,
// "Kept takes"). A take's audio, as the 16 kHz mono WAV segments the recorder already produced,
// is written here while it records, and deleted once its text has been inserted or sent, when
// the reader discards it, and on sign-out or a change of reader. A reload, a crash, or a page
// the system killed therefore loses no speech: the take comes back as a pending voice item near
// the composer it was spoken into, to be retried or discarded.
//
// The rules follow the local snapshots' (lib/localSnapshots), through their hooks:
//  * Takes belong to one reader principal. Nothing is read or written while it is unknown, a
//    take stored for another principal is never returned, and naming a principal deletes every
//    other principal's takes.
//  * A sign-out or a revocation (which advance the shared sign-out generation, then clear the
//    snapshots) deletes every take, and the sign-out waits for it (the snapshots' clear hook).
//    A sign-out in another tab voids them here too (the generation's storage event, and the
//    generation every take is stored under).
//  * Unlike the snapshots, takes are not server reads but the reader's own unsent speech: a
//    clear for an authorization change or a full quota, or an expired session the same reader
//    signs back into, leaves them. A different reader signing in still deletes them.
//  * Best effort: a missing, blocked, or full database means the take lives in memory only, as
//    it did before this store; nothing here throws to a caller.
//
// Bounded: at most VOICE_TAKE_LIMIT takes per reader (the oldest goes first); a minute of audio
// is about 1.9 MB, so even long takes stay a few tens of MB.
//
// The interface is deliberately narrow (save, read, delete, subscribe) so the module can move
// under the local store (lib/localStore) without changing its callers.

import { createIndexedDbOpener } from './idbOpen';
import {
  getLocalSnapshotPrincipal,
  registerLocalSnapshotClearHook,
  subscribeLocalSnapshotPrincipal,
} from './localSnapshots';
import { readSignOutGeneration, SIGN_OUT_GENERATION_KEY } from './signOutGeneration';

const DB_NAME = 'avibe-voice-takes';
const DB_VERSION = 1;
const TAKES = 'takes';
const SEGMENTS = 'segments';

/** The most takes kept per reader; a new one beyond it evicts the oldest. */
const VOICE_TAKE_LIMIT = 3;

/** How a take's words were meant to land: sent as a message (a hold) or put into a draft
 *  (a tap or ⌥Z dictation). */
export type VoiceTakeIntent = 'send' | 'insert';

export type VoiceTakeSegmentInfo = {
  sequence: number;
  final: boolean;
  durationMs: number;
  overlapMs?: number;
  /** A finalize-only marker: the recording ended exactly at a segment boundary. */
  empty?: boolean;
};

export type VoiceTake = {
  /** The dictation id. */
  id: string;
  /** Where its words go: a Session id, or `home` for the Home composer's draft. */
  target: string;
  intent: VoiceTakeIntent;
  createdAt: number;
  updatedAt: number;
  /** recording: still being captured · pending: no text yet · transcribed: text that has not
   *  landed yet. */
  status: 'recording' | 'pending' | 'transcribed';
  text?: string;
  /** Some recorded audio never reached the device (the page died between a segment and its
   *  bytes): `text` holds what was kept, up to the first missing part. */
  truncated?: boolean;
  /** The reader stopped waiting for its words on the surface it was spoken on (the card's ×):
   *  the pending voice items, in any document, do not try it on their own as they first show it.
   *  The page coming back online or to the front, or the reader, retries it. */
  setAside?: boolean;
  /** The `client_message_id` of an in-flight or uncertain send (5xx / lost connection) of this
   *  take, kept across detaches and reloads so Send from the card reuses the exact same delivery
   *  identity and a server-confirmed row retires the card. Cleared on a certain refusal. */
  clientMessageId?: string;
  segments: VoiceTakeSegmentInfo[];
  /** How many times its record was written; set by the store. A writer that is not the take's
   *  keeper (a retry from another surface) updates only the revision it read. */
  revision?: number;
};

type StoredTake = VoiceTake & { principal: string; generation: number };
type StoredSegment = { id: [string, number]; take: string; audio: ArrayBuffer | null };

export const voiceTakeDurationMs = (take: Pick<VoiceTake, 'segments'>): number => {
  const ordered = [...take.segments].sort((left, right) => left.sequence - right.sequence);
  return ordered.reduce((total, segment) => total + Math.max(0, segment.durationMs - (segment.overlapMs ?? 0)), 0);
};

const listeners = new Set<() => void>();
// The sign-out generation when this document last named its reader: a write is fenced to it, so
// a sign-out in any tab stops every writer here until the reader is named again.
let principalGeneration = readGeneration();
// The generation whose sign-out this document has already wiped for.
let wipedGeneration = principalGeneration;

function readGeneration(): number {
  try {
    return readSignOutGeneration();
  } catch {
    return 0;
  }
}

const openDb = createIndexedDbOpener({
  name: DB_NAME,
  version: DB_VERSION,
  onUpgrade: (db) => {
    if (!db.objectStoreNames.contains(TAKES)) db.createObjectStore(TAKES, { keyPath: 'id' });
    if (!db.objectStoreNames.contains(SEGMENTS)) {
      db.createObjectStore(SEGMENTS, { keyPath: 'id' }).createIndex('byTake', 'take');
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
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

async function withStores<T>(
  mode: IDBTransactionMode,
  run: (takes: IDBObjectStore, segments: IDBObjectStore) => Promise<T> | T,
): Promise<T | null> {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction([TAKES, SEGMENTS], mode);
    const result = await run(tx.objectStore(TAKES), tx.objectStore(SEGMENTS));
    await done(tx);
    return result;
  } catch {
    return null;
  }
}

const notifyHere = () => {
  for (const listener of listeners) {
    try {
      listener();
    } catch {
      // One listener cannot stop the others.
    }
  }
};

// Other documents of this origin (the pet window, another tab) hear about every change too.
const channel = (() => {
  try {
    return typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(DB_NAME);
  } catch {
    return null;
  }
})();
if (channel) {
  channel.onmessage = () => {
    const wasPrimed = clientIdIndex !== null;
    invalidateClientIdIndex();
    notifyHere();
    if (wasPrimed) void primeVoiceTakeClientIdIndex();
  };
}

const notify = () => {
  notifyHere();
  try {
    channel?.postMessage('changed');
  } catch {
    // A closed channel only costs the other documents a later read.
  }
};

function deleteTakeIn(takes: IDBObjectStore, segments: IDBObjectStore, id: string): void {
  takes.delete(id);
  segments.delete(IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]));
}

/** Whether a stored take may be read or written by the current reader. */
const owned = (record: StoredTake | undefined, owner: string): record is StoredTake => (
  record !== undefined && record.principal === owner && record.generation === readGeneration()
);

/** Who may write, and under which sign-out generation: a writer holds this from when its take
 *  begins, and every write it makes must still match it. */
export type VoiceTakeFence = { principal: string; generation: number };

/** The current reader's fence, or null while the reader is unknown or after a sign-out (in any
 *  tab) since this document last named it. */
export function voiceTakeFence(): VoiceTakeFence | null {
  const principal = getLocalSnapshotPrincipal();
  const generation = readGeneration();
  if (!principal || principalGeneration !== generation) return null;
  return { principal, generation };
}

/** The fence's reader, while the fence still holds. */
function writer(fence: VoiceTakeFence | null = voiceTakeFence()): string | null {
  const current = voiceTakeFence();
  if (!fence || !current || current.principal !== fence.principal || current.generation !== fence.generation) return null;
  return fence.principal;
}

/**
 * Stores a take's details (not its audio). A new take beyond `VOICE_TAKE_LIMIT` evicts the
 * oldest the reader keeps. Resolves false when nothing could be stored.
 */
export async function saveVoiceTake(take: VoiceTake, fence?: VoiceTakeFence | null): Promise<boolean> {
  const owner = writer(fence === undefined ? voiceTakeFence() : fence);
  if (!owner) return false;
  const generation = readGeneration();
  const evictedIds: string[] = [];
  const saved = await withStores('readwrite', async (takes, segments) => {
    const all = (await settle(takes.getAll() as IDBRequest<StoredTake[]>)).filter((record) => owned(record, owner));
    if (!all.some((record) => record.id === take.id)) {
      const others = all.sort((left, right) => left.createdAt - right.createdAt);
      for (const old of others.slice(0, Math.max(0, others.length - (VOICE_TAKE_LIMIT - 1)))) {
        deleteTakeIn(takes, segments, old.id);
        evictedIds.push(old.id);
      }
    }
    const existing = all.find((record) => record.id === take.id);
    takes.put({ ...take, principal: owner, generation, revision: (existing?.revision ?? 0) + 1 } satisfies StoredTake);
    return true;
  });
  if (saved) {
    clientIdIndexVersion += 1;
    for (const oldId of evictedIds) removeFromClientIdIndex(oldId);
    setInClientIdIndex(owner, generation, take.id, take.target, take.clientMessageId);
    deletedTakes.delete(take.id);
    invalidateClientIdSnapshots();
    notify();
  }
  return saved === true;
}

/** Updates a take the reader still keeps; one deleted meanwhile (discarded, landed) stays
 *  deleted. With `ifRevision`, only while the stored take is still at that revision: a take its
 *  keeper advanced meanwhile (more segments, its own text) is never set back. Resolves false
 *  when nothing was updated. */
export async function updateVoiceTake(take: VoiceTake, fence?: VoiceTakeFence | null, ifRevision?: number): Promise<boolean> {
  const owner = writer(fence === undefined ? voiceTakeFence() : fence);
  if (!owner) return false;
  const updatedGeneration = await withStores('readwrite', async (takes) => {
    const record = await settle(takes.get(take.id) as IDBRequest<StoredTake | undefined>);
    if (!owned(record, owner)) return null;
    const revision = record.revision ?? 0;
    if (ifRevision !== undefined && revision !== ifRevision) return null;
    takes.put({ ...take, principal: owner, generation: record.generation, revision: revision + 1 } satisfies StoredTake);
    return record.generation;
  });
  if (updatedGeneration !== null) {
    clientIdIndexVersion += 1;
    setInClientIdIndex(owner, updatedGeneration, take.id, take.target, take.clientMessageId);
    invalidateClientIdSnapshots();
    notify();
  }
  return updatedGeneration !== null;
}

/** Stores one segment's audio (the WAV bytes, or null for a finalize-only marker). */
export async function saveVoiceTakeAudio(
  id: string,
  sequence: number,
  audio: Blob | null,
  fence?: VoiceTakeFence | null,
): Promise<boolean> {
  const owner = writer(fence === undefined ? voiceTakeFence() : fence);
  if (!owner) return false;
  // Bytes, not the Blob: a Blob held across a suspended page may not be readable on iOS.
  const bytes = audio ? await audio.arrayBuffer().catch(() => null) : null;
  if (audio && !bytes) return false;
  const saved = await withStores('readwrite', async (takes, segments) => {
    // Checked again here: a sign-out may have landed while the bytes were read.
    if (writer(fence === undefined ? voiceTakeFence() : fence) !== owner) return false;
    const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
    if (!owned(record, owner)) return false;
    segments.put({ id: [id, sequence], take: id, audio: bytes } satisfies StoredSegment);
    return true;
  });
  return saved === true;
}

/** Whether the reader a read began for is still the reader, under the same sign-out generation:
 *  a read that outlived a change of reader returns nothing (as the local snapshots do). */
const stillReading = (owner: string, generation: number): boolean => (
  getLocalSnapshotPrincipal() === owner && readGeneration() === generation
);

/** Like `readVoiceTakes`, returning `null` when IndexedDB or reader state cannot be read so callers can fail safe. */
export async function readVoiceTakesOrNull(target?: string): Promise<VoiceTake[] | null> {
  const owner = getLocalSnapshotPrincipal();
  if (!owner) return null;
  const generation = readGeneration();
  const records = await withStores('readonly', (takes) => settle(takes.getAll() as IDBRequest<StoredTake[]>));
  if (records === null || !stillReading(owner, generation)) return null;
  return records
    .filter((record) => owned(record, owner) && (target === undefined || record.target === target))
    .sort((left, right) => left.createdAt - right.createdAt)
    .map(({ principal: _principal, generation: _generation, ...take }) => take);
}

/** The reader's kept takes, oldest first; only those for `target` when it is given. */
export async function readVoiceTakes(target?: string): Promise<VoiceTake[]> {
  return (await readVoiceTakesOrNull(target)) ?? [];
}

/** A kept take's audio, as fresh Blobs (one per stored segment, by sequence). */
export async function readVoiceTakeAudio(id: string): Promise<Map<number, Blob | null>> {
  const audio = new Map<number, Blob | null>();
  const owner = getLocalSnapshotPrincipal();
  if (!owner) return audio;
  const generation = readGeneration();
  const found = await withStores('readonly', async (takes, segments) => {
    const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
    if (!owned(record, owner)) return [];
    return settle(segments.index('byTake').getAll(id) as IDBRequest<StoredSegment[]>);
  });
  if (!stillReading(owner, generation)) return audio;
  for (const segment of found ?? []) {
    audio.set(segment.id[1], segment.audio ? new Blob([segment.audio], { type: 'audio/wav' }) : null);
  }
  return audio;
}

/** Updates only a kept take's `clientMessageId` in place; one deleted meanwhile stays deleted. */
export async function setVoiceTakeClientMessageId(
  id: string,
  clientMessageId: string | undefined,
  fence?: VoiceTakeFence | null,
): Promise<boolean> {
  const owner = writer(fence === undefined ? voiceTakeFence() : fence);
  if (!owner) return false;
  const updated = await withStores('readwrite', async (takes) => {
    const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
    if (!owned(record, owner)) return null;
    const next: StoredTake = {
      ...record,
      updatedAt: Date.now(),
      revision: (record.revision ?? 0) + 1,
    };
    if (clientMessageId) next.clientMessageId = clientMessageId;
    else delete next.clientMessageId;
    takes.put(next);
    return { target: record.target, generation: record.generation };
  });
  if (updated) {
    clientIdIndexVersion += 1;
    setInClientIdIndex(owner, updated.generation, id, updated.target, clientMessageId);
    invalidateClientIdSnapshots();
    notify();
  }
  return updated !== null;
}

// In-memory index of kept takes that carry a `clientMessageId`, read once readonly per
// `(owner, generation)` and maintained across writes so ordinary chats and streamed messages
// never open IndexedDB unless a row actually matches a kept take's `clientMessageId`.
const EMPTY_CLIENT_IDS: ReadonlySet<string> = new Set();
let clientIdIndex: {
  owner: string;
  generation: number;
  byTarget: Map<string, Map<string, string>>;
} | null = null;
let clientIdIndexVersion = 0;
let clientIdIndexLoad: {
  owner: string;
  generation: number;
  version: number;
  promise: Promise<Map<string, Map<string, string>> | null>;
} | null = null;
let clientIdSnapshots = new Map<string, ReadonlySet<string>>();

function invalidateClientIdSnapshots(): void {
  if (clientIdSnapshots.size > 0) clientIdSnapshots = new Map();
}

function invalidateClientIdIndex(): void {
  clientIdIndexVersion += 1;
  clientIdIndex = null;
  invalidateClientIdSnapshots();
}

function removeFromClientIdIndex(takeId: string): void {
  if (!clientIdIndex) return;
  for (const [target, map] of clientIdIndex.byTarget) {
    if (map.delete(takeId) && map.size === 0) {
      clientIdIndex.byTarget.delete(target);
    }
  }
}

function setInClientIdIndex(
  owner: string,
  generation: number,
  takeId: string,
  target: string,
  clientMessageId: string | undefined,
): void {
  if (!clientIdIndex || clientIdIndex.owner !== owner || clientIdIndex.generation !== generation) return;
  removeFromClientIdIndex(takeId);
  if (!clientMessageId) return;
  let map = clientIdIndex.byTarget.get(target);
  if (!map) {
    map = new Map();
    clientIdIndex.byTarget.set(target, map);
  }
  map.set(takeId, clientMessageId);
}

async function loadClientIdIndex(
  owner: string,
  generation: number,
): Promise<Map<string, Map<string, string>> | null> {
  for (let attempt = 0; attempt < 4; attempt += 1) {
    if (clientIdIndex && clientIdIndex.owner === owner && clientIdIndex.generation === generation) {
      return clientIdIndex.byTarget;
    }
    const version = clientIdIndexVersion;
    if (
      clientIdIndexLoad
      && clientIdIndexLoad.owner === owner
      && clientIdIndexLoad.generation === generation
      && clientIdIndexLoad.version === version
    ) {
      return clientIdIndexLoad.promise;
    }
    let raced = false;
    const load = (async () => {
      const records = await withStores('readonly', (takes) => settle(takes.getAll() as IDBRequest<StoredTake[]>));
      if (records === null || !stillReading(owner, generation)) return null;
      if (clientIdIndexVersion !== version) {
        raced = true;
        return null;
      }
      const byTarget = new Map<string, Map<string, string>>();
      for (const record of records) {
        if (!owned(record, owner) || !record.clientMessageId) continue;
        let map = byTarget.get(record.target);
        if (!map) {
          map = new Map();
          byTarget.set(record.target, map);
        }
        map.set(record.id, record.clientMessageId);
      }
      clientIdIndex = { owner, generation, byTarget };
      invalidateClientIdSnapshots();
      if (byTarget.size > 0) notifyHere();
      return byTarget;
    })();
    const entry = { owner, generation, version, promise: load };
    clientIdIndexLoad = entry;
    let result: Map<string, Map<string, string>> | null;
    try {
      result = await load;
    } finally {
      if (clientIdIndexLoad === entry) clientIdIndexLoad = null;
    }
    if (!raced) return result;
  }
  return null;
}

/** Ensures the in-memory `clientMessageId` index for the current reader is loaded (at most one
 *  readonly IndexedDB read per reader; no-op once populated). */
export async function primeVoiceTakeClientIdIndex(): Promise<void> {
  const owner = getLocalSnapshotPrincipal();
  if (!owner) return;
  const generation = readGeneration();
  await loadClientIdIndex(owner, generation);
}

/** The `clientMessageId`s of non-live, non-landing kept takes for `target`, read synchronously
 *  from memory (stable reference for `useSyncExternalStore`; empty when none exist). */
export function getPendingVoiceTakeClientIds(target: string | null): ReadonlySet<string> {
  if (!target) return EMPTY_CLIENT_IDS;
  const owner = getLocalSnapshotPrincipal();
  const generation = readGeneration();
  if (!owner || !clientIdIndex || clientIdIndex.owner !== owner || clientIdIndex.generation !== generation) {
    return EMPTY_CLIENT_IDS;
  }
  const cached = clientIdSnapshots.get(target);
  if (cached) return cached;
  const entries = clientIdIndex.byTarget.get(target);
  if (!entries || entries.size === 0) {
    clientIdSnapshots.set(target, EMPTY_CLIENT_IDS);
    return EMPTY_CLIENT_IDS;
  }
  let ids: Set<string> | null = null;
  for (const [takeId, clientId] of entries) {
    if (live.has(takeId) || inFlightLandings.has(takeId) || deletedTakes.has(takeId)) continue;
    (ids ??= new Set()).add(clientId);
  }
  const result: ReadonlySet<string> = ids ?? EMPTY_CLIENT_IDS;
  clientIdSnapshots.set(target, result);
  return result;
}

/** Retires any kept take for `target` whose uncertain `clientMessageId` is already present on
 *  the server, opening a readwrite transaction only when an in-memory indexed take matches. */
export async function retireLandedVoiceTakes(
  target: string,
  confirmedClientIds: ReadonlySet<string>,
): Promise<number> {
  if (!target || confirmedClientIds.size === 0) return 0;
  const owner = getLocalSnapshotPrincipal();
  if (!owner) return 0;
  const generation = readGeneration();
  const byTarget = await loadClientIdIndex(owner, generation);
  if (!byTarget || !stillReading(owner, generation)) return 0;
  const entries = byTarget.get(target);
  if (!entries || entries.size === 0) return 0;
  const matchingIds: string[] = [];
  for (const [takeId, clientId] of entries) {
    if (!confirmedClientIds.has(clientId)) continue;
    if (live.has(takeId) || inFlightLandings.has(takeId) || deletedTakes.has(takeId)) continue;
    matchingIds.push(takeId);
  }
  if (matchingIds.length === 0) return 0;
  const removedIds = await withStores('readwrite', async (takes, segments) => {
    if (!stillReading(owner, generation)) return [] as string[];
    const deleted: string[] = [];
    for (const takeId of matchingIds) {
      if (live.has(takeId) || inFlightLandings.has(takeId)) continue;
      const record = await settle(takes.get(takeId) as IDBRequest<StoredTake | undefined>);
      if (!owned(record, owner) || record.target !== target) continue;
      if (!record.clientMessageId || !confirmedClientIds.has(record.clientMessageId)) continue;
      deleteTakeIn(takes, segments, takeId);
      deleted.push(takeId);
    }
    return deleted;
  });
  if (removedIds && removedIds.length > 0) {
    clientIdIndexVersion += 1;
    for (const takeId of removedIds) {
      markDeleted(takeId);
      removeFromClientIdIndex(takeId);
    }
    invalidateClientIdSnapshots();
    notify();
    return removedIds.length;
  }
  return 0;
}

/**
 * Lands a kept take's words once, across documents: claims the take, checks the reader still
 * keeps it (another tab may have sent it already), runs `land` (into a draft, or as a message),
 * and deletes the take once it landed. Resolves false, without running `land`, while another
 * surface holds the take or once it is gone.
 */
export async function landVoiceTake(
  id: string,
  land: (take: VoiceTake) => boolean | Promise<boolean>,
): Promise<boolean> {
  if (inFlightClaims.has(id) || inFlightLandings.has(id)) return false;
  inFlightLandings.add(id);
  invalidateClientIdSnapshots();
  notifyHere();
  try {
    const claimed = await claimVoiceTake(id, async () => {
      const owner = getLocalSnapshotPrincipal();
      if (!owner) return false;
      const generation = readGeneration();
      const stored = await withStores('readonly', async (takes) => {
        const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
        if (!owned(record, owner)) return null;
        const { principal: _principal, generation: _generation, ...take } = record;
        return take;
      });
      // Checked again right before the words go anywhere: the reader may have changed meanwhile.
      if (!stored || !stillReading(owner, generation) || !(await land(stored))) return false;
      await deleteVoiceTake(id);
      return true;
    });
    return claimed?.value ?? false;
  } finally {
    inFlightLandings.delete(id);
    invalidateClientIdSnapshots();
    notifyHere();
  }
}

/** Deletes a take and its audio: its words landed, or the reader discarded it. */
export async function deleteVoiceTake(id: string): Promise<void> {
  const removed = await withStores('readwrite', (takes, segments) => {
    deleteTakeIn(takes, segments, id);
    return true;
  });
  if (removed) {
    clientIdIndexVersion += 1;
    markDeleted(id);
    removeFromClientIdIndex(id);
    invalidateClientIdSnapshots();
    notify();
  }
}

// Takes a surface of this document holds in memory right now (a card shows it, a composer
// retains it, a retry is sending it). The pending voice items leave these to their owner.
const live = new Set<string>();
// Synchronous same-document claim mutex so two rapid presses (or environments without Web Locks)
// can never run two landings/retries on the same take concurrently.
const inFlightClaims = new Set<string>();
// Takes currently being landed into a draft or sent as a message from the pending card: hidden
// immediately so the card never stands beside its optimistic bubble while the POST is in flight.
const inFlightLandings = new Set<string>();
// Takes already deleted in this document, so a synchronous re-render while IndexedDB re-reads
// never flashes a just-landed or discarded card back on screen for a frame.
const deletedTakes = new Set<string>();
const MAX_DELETED_TAKES = 64;
function markDeleted(id: string): void {
  deletedTakes.delete(id);
  deletedTakes.add(id);
  while (deletedTakes.size > MAX_DELETED_TAKES) {
    const oldest = deletedTakes.values().next().value;
    if (oldest === undefined) break;
    deletedTakes.delete(oldest);
  }
}

// The same, across the documents of this origin: a surface holding a take also holds a Web Lock
// named for it, so another tab, the pet window, or the Home Screen app sees the take is owned
// (still recording, still finalizing) and leaves it alone. The browser releases the lock when the
// surface lets go, and when its document goes away (closed, reloaded, killed), which is exactly
// when the take becomes the pending voice items' to recover. Where the browser has no Web Locks,
// only this document knows; the revision check still keeps a recovery from setting a take back.
const LOCK_PREFIX = 'avibe-voice-take:';
const holds = new Map<string, () => Promise<void>>();

function lockManager(): LockManager | null {
  try {
    return typeof navigator !== 'undefined' && navigator.locks ? navigator.locks : null;
  } catch {
    return null;
  }
}

function hold(id: string): void {
  const manager = lockManager();
  if (!manager) return;
  let letGo!: () => void;
  const until = new Promise<void>((resolve) => {
    letGo = resolve;
  });
  let request: Promise<unknown>;
  try {
    request = manager.request(LOCK_PREFIX + id, () => until).catch(() => undefined);
  } catch {
    return;
  }
  holds.set(id, async () => {
    letGo();
    await request;
  });
}

/** Lets go of this document's lock on a take; resolves once another document can see it is free. */
function letGoOf(id: string): Promise<void> {
  const release = holds.get(id);
  holds.delete(id);
  return release ? release() : Promise.resolve();
}

/** Marks a take as held by a live surface of this document, or no longer. */
export function setVoiceTakeLive(id: string, held: boolean): void {
  if (held === live.has(id)) return;
  if (held) {
    live.add(id);
    invalidateClientIdSnapshots();
    hold(id);
    notify();
    return;
  }
  live.delete(id);
  invalidateClientIdSnapshots();
  // Readers here and elsewhere read again once the lock is gone, so they find the take free.
  void letGoOf(id).then(notify);
}

/** The takes some document of this origin holds now (a surface records or shows it, or a
 *  recovery is sending it). Empty where the browser cannot tell. */
export async function heldVoiceTakes(): Promise<Set<string>> {
  const manager = lockManager();
  if (!manager) return new Set();
  try {
    const state = await manager.query();
    return new Set([...(state.held ?? []), ...(state.pending ?? [])]
      .map((lock) => lock.name ?? '')
      .filter((name) => name.startsWith(LOCK_PREFIX))
      .map((name) => name.slice(LOCK_PREFIX.length)));
  } catch {
    return new Set();
  }
}

/**
 * Resolves once no surface in any document holds the take: its owner let go, or its page went
 * away (closed, crashed, killed), which tells no one. Never resolves where the browser cannot
 * tell, nor once `signal` aborts.
 */
export function voiceTakeFreed(id: string, signal: AbortSignal): Promise<void> {
  const manager = lockManager();
  const never = new Promise<void>(() => undefined);
  if (!manager) return never;
  try {
    return manager.request(LOCK_PREFIX + id, { mode: 'shared', signal }, () => undefined).then(() => undefined, () => never);
  } catch {
    return never;
  }
}

/**
 * Runs `work` as the take's only owner across documents, holding its lock throughout, or not at
 * all when another surface (in any document) holds it: resolves null then. Without Web Locks it
 * always runs.
 */
export async function claimVoiceTake<T>(id: string, work: () => Promise<T>): Promise<{ value: T } | null> {
  if (inFlightClaims.has(id)) return null;
  inFlightClaims.add(id);
  const manager = lockManager();
  let claimed = false;
  try {
    if (!manager) return { value: await work() };
    return await manager.request(LOCK_PREFIX + id, { ifAvailable: true }, async (lock) => {
      if (!lock) return null;
      claimed = true;
      // Other documents read again, and leave the take alone while it is claimed.
      notify();
      return { value: await work() };
    });
  } finally {
    inFlightClaims.delete(id);
    // Other documents left the take alone while it was claimed: they read it again now.
    if (claimed) notify();
  }
}

export function isVoiceTakeLive(id: string): boolean {
  return live.has(id);
}

/** True while this document is actively landing a kept take (inserting or sending from its card). */
export function isVoiceTakeLanding(id: string): boolean {
  return inFlightLandings.has(id);
}

/** True once this document has deleted a take (landed, retired, or discarded), preventing a
 *  one-frame re-appearance before the async IndexedDB re-read commits. */
export function isVoiceTakeDeleted(id: string): boolean {
  return deletedTakes.has(id);
}

/** Called whenever the kept takes change in this document. */
export function subscribeVoiceTakes(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

async function deleteWhere(keep: (record: StoredTake) => boolean): Promise<void> {
  const removedIds = await withStores('readwrite', async (takes, segments) => {
    const records = await settle(takes.getAll() as IDBRequest<StoredTake[]>);
    const deleted: string[] = [];
    for (const record of records) {
      if (keep(record)) continue;
      deleteTakeIn(takes, segments, record.id);
      deleted.push(record.id);
    }
    return deleted;
  });
  if (removedIds && removedIds.length > 0) {
    clientIdIndexVersion += 1;
    for (const id of removedIds) {
      markDeleted(id);
      removeFromClientIdIndex(id);
    }
    invalidateClientIdSnapshots();
    notify();
  }
}

// The reader's changes: a different reader deletes every other reader's takes; a sign-out or
// revocation (which advances the shared sign-out generation and clears the reader) deletes all.
let wipe: Promise<void> = Promise.resolve();

/** Deletes every take stored before a sign-out the shared generation shows, once. Writers stay
 *  fenced until the reader is named again. */
function noteSignOut(): Promise<void> {
  const generation = readGeneration();
  if (generation !== wipedGeneration) {
    wipedGeneration = generation;
    deletedTakes.clear();
    invalidateClientIdIndex();
    wipe = deleteWhere((record) => record.generation === generation);
  }
  return wipe;
}

let watching = false;
function watchReader(): void {
  if (watching || typeof window === 'undefined') return;
  watching = true;
  // The sign-out waits for this before it navigates away. An authorization change or a full
  // quota clears the snapshots without moving the generation, and leaves the takes.
  registerLocalSnapshotClearHook(noteSignOut);
  subscribeLocalSnapshotPrincipal((next) => {
    const shouldPrime = clientIdIndex !== null || clientIdIndexLoad !== null;
    invalidateClientIdIndex();
    const signedOut = readGeneration() !== wipedGeneration ? noteSignOut() : Promise.resolve();
    if (!next) {
      void signedOut.then(notify);
      return;
    }
    // A reader named (again): writes are allowed under the generation of now.
    principalGeneration = readGeneration();
    // Readers that read while the reader was unknown found nothing: they read again.
    void signedOut
      .then(() => deleteWhere((record) => record.principal === next))
      .finally(() => {
        if (shouldPrime) void primeVoiceTakeClientIdIndex();
        notify();
      });
  });
  window.addEventListener('storage', (event) => {
    if (event.key === SIGN_OUT_GENERATION_KEY) void noteSignOut();
  });
}
watchReader();
