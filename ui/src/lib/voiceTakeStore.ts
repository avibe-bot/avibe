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

import {
  parseOwnerKey,
  type HomeIdentity,
} from './homeIdentity';
import { createIndexedDbOpener } from './idbOpen';
import {
  getLocalSnapshotPrincipal,
  registerLocalSnapshotClearHook,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from './localSnapshots';
import {
  HOME_VOICE_SIGNOUT_GEN_PREFIX,
  readHomeVoiceSignOutGeneration,
  readKnownSignOutGeneration,
  readSignOutGeneration,
  SIGN_OUT_GENERATION_KEY,
  syncKnownSignOutGeneration,
} from './signOutGeneration';

// Legacy/local recordings stay in `avibe-voice-takes` (matching previous releases).
// Marked remote recordings live in their own IndexedDB database `avibe-voice-takes-v2`
// so reverting to a release that deletes unrecognised principals from `avibe-voice-takes`
// (or an old tab left open across the update) never destroys marked recordings.
const LEGACY_DB_NAME = 'avibe-voice-takes';
const MARKED_DB_NAME = 'avibe-voice-takes-v2';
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
  /** Originating home+person read from this take's stored owner key, or null for an unmarked legacy/local take. */
  origin?: HomeIdentity | null;
};

type StoredTake = VoiceTake & {
  principal: string;
  generation: number;
  /** Global `SIGN_OUT_GENERATION_KEY` when stored in `avibe-voice-takes-v2`; used to
   *  detect and remove takes if an older release signed out while this release was absent. */
  globalGeneration?: number;
};
type StoredSegment = { id: [string, number]; take: string; audio: ArrayBuffer | null };

export const voiceTakeDurationMs = (take: Pick<VoiceTake, 'segments'>): number => {
  const ordered = [...take.segments].sort((left, right) => left.sequence - right.sequence);
  return ordered.reduce((total, segment) => total + Math.max(0, segment.durationMs - (segment.overlapMs ?? 0)), 0);
};

const listeners = new Set<() => void>();

function readGeneration(): number {
  try {
    return readSignOutGeneration();
  } catch {
    return 0;
  }
}

function readGenerationFor(owner: string | null): number {
  const parsed = parseOwnerKey(owner);
  if (parsed) return readHomeVoiceSignOutGeneration(parsed.homeMark);
  return readGeneration();
}

// The sign-out generation when this document last named its reader: a write is fenced to it, so
// a sign-out in any tab stops every writer here until the reader is named again. Seed from the
// already-named owner if the store loaded lazily after authorization, while keeping the global
// cleanup counter separate.
let principalGeneration = readGenerationFor(getLocalSnapshotPrincipal());
// The global sign-out generation whose sign-out this document has already wiped for.
let wipedGeneration = readGeneration();

const createVoiceDbOpener = (name: string) => createIndexedDbOpener({
  name,
  version: DB_VERSION,
  onUpgrade: (db) => {
    if (!db.objectStoreNames.contains(TAKES)) db.createObjectStore(TAKES, { keyPath: 'id' });
    if (!db.objectStoreNames.contains(SEGMENTS)) {
      db.createObjectStore(SEGMENTS, { keyPath: 'id' }).createIndex('byTake', 'take');
    }
  },
});

const openLegacyDb = createVoiceDbOpener(LEGACY_DB_NAME);
const openMarkedDb = createVoiceDbOpener(MARKED_DB_NAME);

const isMarkedOwner = (owner: string | null): boolean => parseOwnerKey(owner) !== null;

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

async function withDbStores<T>(
  opener: () => Promise<IDBDatabase | null>,
  mode: IDBTransactionMode,
  run: (takes: IDBObjectStore, segments: IDBObjectStore) => Promise<T> | T,
): Promise<T | null> {
  const db = await opener();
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

const openersForOwner = (owner: string): Array<() => Promise<IDBDatabase | null>> =>
  isMarkedOwner(owner) ? [openMarkedDb, openLegacyDb] : [openLegacyDb];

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
    return typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(LEGACY_DB_NAME);
  } catch {
    return null;
  }
})();
if (channel) channel.onmessage = () => notifyHere();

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

/** True when a release that does not know `avibe-voice-takes-v2` bumped the
 *  shared `SIGN_OUT_GENERATION_KEY` since the last sign-out recorded by this release. */
function hasUnrecognizedOldVersionSignOut(): boolean {
  return readSignOutGeneration() > readKnownSignOutGeneration();
}

/** Whether a stored take may be read or written by the current reader. */
function owned(record: StoredTake | undefined, owner: string): record is StoredTake {
  if (record === undefined) return false;
  if (record.generation !== readGenerationFor(record.principal)) return false;
  // If an older build ran a sign-out while this build was absent, refuse to show
  // any marked take written before that sign-out immediately (even before cleanup finishes).
  if (isMarkedOwner(record.principal) && hasUnrecognizedOldVersionSignOut()) {
    if ((record.globalGeneration ?? 0) < readSignOutGeneration()) return false;
  }
  if (record.principal === owner) return true;
  const parsedOwner = parseOwnerKey(owner);
  return Boolean(parsedOwner && !parseOwnerKey(record.principal) && record.principal === parsedOwner.principal);
}

function hydrateVoiceTake(record: StoredTake): VoiceTake {
  const { principal, generation: _generation, globalGeneration: _globalGen, ...rest } = record;
  return { ...rest, origin: parseOwnerKey(principal) };
}

/** Who may write, and under which sign-out generation: a writer holds this from when its take
 *  begins, and every write it makes must still match it. */
export type VoiceTakeFence = { principal: string; generation: number };

/** The current reader's fence, or null while the reader is unknown or after a sign-out (in any
 *  tab) since this document last named it. */
export function voiceTakeFence(): VoiceTakeFence | null {
  const principal = getLocalSnapshotPrincipal();
  const generation = readGenerationFor(principal);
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
  const activeFence = fence === undefined ? voiceTakeFence() : fence;
  const owner = writer(activeFence);
  if (!owner || !activeFence) return false;
  const targetOpener = isMarkedOwner(owner) ? openMarkedDb : openLegacyDb;
  const saved = await withDbStores(targetOpener, 'readwrite', async (takes, segments) => {
    const all = (await settle(takes.getAll() as IDBRequest<StoredTake[]>)).filter((record) => owned(record, owner));
    // Re-check the writer fence after awaiting IndexedDB so a sign-out during
    // open/getAll cannot stamp a departing take with the post-sign-out generation.
    if (writer(activeFence) !== owner) return false;
    if (!all.some((record) => record.id === take.id)) {
      const others = all.sort((left, right) => left.createdAt - right.createdAt);
      for (const old of others.slice(0, Math.max(0, others.length - (VOICE_TAKE_LIMIT - 1)))) {
        deleteTakeIn(takes, segments, old.id);
      }
    }
    const { origin: _origin, ...cleanTake } = take;
    const existing = all.find((record) => record.id === take.id);
    // Preserve an existing unmarked take's principal/generation rather than relabelling it.
    const storedPrincipal = existing ? existing.principal : owner;
    const generation = existing ? existing.generation : activeFence.generation;
    const globalGeneration = existing?.globalGeneration ?? readGeneration();
    const record: StoredTake = {
      ...cleanTake,
      principal: storedPrincipal,
      generation,
      ...(isMarkedOwner(storedPrincipal) ? { globalGeneration } : {}),
      revision: (existing?.revision ?? 0) + 1,
    };
    takes.put(record);
    return true;
  });
  if (saved) {
    // Establish KNOWN_SIGNOUT_GEN_KEY baseline on first marked save so any later
    // sign-out under a reverted older build is detected as `signOutGen > knownGen`.
    if (isMarkedOwner(owner) && !hasUnrecognizedOldVersionSignOut()) {
      syncKnownSignOutGeneration(readGeneration());
    }
    deletedTakes.delete(take.id);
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
  for (const opener of openersForOwner(owner)) {
    const updated = await withDbStores(opener, 'readwrite', async (takes) => {
      const record = await settle(takes.get(take.id) as IDBRequest<StoredTake | undefined>);
      if (!owned(record, owner)) return false;
      const revision = record.revision ?? 0;
      if (ifRevision !== undefined && revision !== ifRevision) return false;
      const { origin: _origin, ...cleanTake } = take;
      // Keep the take's original stored principal/homeMark (never relabel unmarked takes).
      takes.put({
        ...cleanTake,
        principal: record.principal,
        generation: record.generation,
        ...(record.globalGeneration !== undefined ? { globalGeneration: record.globalGeneration } : {}),
        revision: revision + 1,
      } satisfies StoredTake);
      return true;
    });
    if (updated) {
      notify();
      return true;
    }
  }
  return false;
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
  for (const opener of openersForOwner(owner)) {
    const saved = await withDbStores(opener, 'readwrite', async (takes, segments) => {
      // Checked again here: a sign-out may have landed while the bytes were read.
      if (writer(fence === undefined ? voiceTakeFence() : fence) !== owner) return false;
      const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
      if (!owned(record, owner)) return false;
      segments.put({ id: [id, sequence], take: id, audio: bytes } satisfies StoredSegment);
      return true;
    });
    if (saved) return true;
  }
  return false;
}

/** Whether the reader a read began for is still the reader, under the same sign-out generation:
 *  a read that outlived a change of reader returns nothing (as the local snapshots do). */
const stillReading = (owner: string, generation: number): boolean => (
  getLocalSnapshotPrincipal() === owner && readGenerationFor(owner) === generation
);

/** Remove any marked takes written before a sign-out made under an older release
 *  (which bumped `SIGN_OUT_GENERATION_KEY` without knowing `avibe-voice-takes-v2`). */
async function reconcileOldVersionSignOut(): Promise<void> {
  if (!hasUnrecognizedOldVersionSignOut()) return;
  const currentGlobalGen = readGeneration();
  await deleteWhere(
    (record) => (record.globalGeneration ?? 0) >= currentGlobalGen,
    [openMarkedDb],
  );
  syncKnownSignOutGeneration(currentGlobalGen);
}

/** Crash-safe move of a reader's pre-update takes from `avibe-voice-takes` into
 *  `avibe-voice-takes-v2`: writes take + audio segments into the new database
 *  FIRST, then removes the old copy ONLY after the new transaction commits.
 *  If cut off in between, deduplication by `id` in `readVoiceTakesOrNull`
 *  ensures nothing is lost and nothing is shown twice. */
export async function migrateLegacyVoiceTakesForOwner(owner: string): Promise<void> {
  const parsed = parseOwnerKey(owner);
  if (!parsed) return;
  const legacyTakes = await withDbStores(openLegacyDb, 'readonly', async (takes, segments) => {
    const all = await settle(takes.getAll() as IDBRequest<StoredTake[]>);
    const matching = all.filter(
      (record) =>
        parseOwnerKey(record.principal) === null
        && record.principal === parsed.principal
        && record.generation === readGeneration(),
    );
    const items: Array<{ take: StoredTake; segments: StoredSegment[] }> = [];
    for (const take of matching) {
      const segs = await settle(segments.index('byTake').getAll(take.id) as IDBRequest<StoredSegment[]>);
      items.push({ take, segments: segs ?? [] });
    }
    return items;
  });
  if (!legacyTakes || legacyTakes.length === 0) return;
  const homeGen = readHomeVoiceSignOutGeneration(parsed.homeMark);
  const globalGen = readGeneration();
  const movedIds: string[] = [];
  for (const item of legacyTakes) {
    // Step 1: write take + audio into `avibe-voice-takes-v2` first (without overwriting
    // an already-migrated record if a previous run was cut off before Step 2).
    const written = await withDbStores(openMarkedDb, 'readwrite', async (takes, segments) => {
      const existing = await settle(takes.get(item.take.id) as IDBRequest<StoredTake | undefined>);
      if (!existing) {
        const migrated: StoredTake = {
          ...item.take,
          principal: owner,
          generation: homeGen,
          globalGeneration: globalGen,
        };
        takes.put(migrated);
        for (const seg of item.segments) segments.put(seg);
      }
      return true;
    });
    if (!written) continue;
    // Step 2: remove from legacy `avibe-voice-takes` ONLY after new DB committed.
    const removed = await withDbStores(openLegacyDb, 'readwrite', (takes, segments) => {
      deleteTakeIn(takes, segments, item.take.id);
      return true;
    });
    if (removed) movedIds.push(item.take.id);
  }
  if (movedIds.length > 0) {
    if (!hasUnrecognizedOldVersionSignOut()) syncKnownSignOutGeneration(globalGen);
    notify();
  }
}

/** Like `readVoiceTakes`, returning `null` when IndexedDB or reader state cannot be read so callers can fail safe. */
export async function readVoiceTakesOrNull(target?: string): Promise<VoiceTake[] | null> {
  const owner = getLocalSnapshotPrincipal();
  if (!owner) return null;
  if (isMarkedOwner(owner)) {
    if (hasUnrecognizedOldVersionSignOut()) {
      await reconcileOldVersionSignOut();
    }
    await migrateLegacyVoiceTakesForOwner(owner);
  }
  const generation = readGenerationFor(owner);
  const openers = openersForOwner(owner);
  const batches = await Promise.all(
    openers.map((opener) => withDbStores(opener, 'readonly', (takes) => settle(takes.getAll() as IDBRequest<StoredTake[]>))),
  );
  if (batches.some((batch) => batch === null) || !stillReading(owner, generation)) return null;
  const seen = new Set<string>();
  const combined: StoredTake[] = [];
  for (const batch of batches) {
    for (const record of batch ?? []) {
      if (seen.has(record.id)) continue;
      if (owned(record, owner) && (target === undefined || record.target === target)) {
        seen.add(record.id);
        combined.push(record);
      }
    }
  }
  return combined
    .sort((left, right) => left.createdAt - right.createdAt)
    .map(hydrateVoiceTake);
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
  const generation = readGenerationFor(owner);
  for (const opener of openersForOwner(owner)) {
    const found = await withDbStores(opener, 'readonly', async (takes, segments) => {
      const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
      if (!owned(record, owner)) return null;
      return settle(segments.index('byTake').getAll(id) as IDBRequest<StoredSegment[]>);
    });
    if (!stillReading(owner, generation)) return audio;
    if (found) {
      for (const segment of found) {
        audio.set(segment.id[1], segment.audio ? new Blob([segment.audio], { type: 'audio/wav' }) : null);
      }
      return audio;
    }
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
  for (const opener of openersForOwner(owner)) {
    const updated = await withDbStores(opener, 'readwrite', async (takes) => {
      const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
      if (!owned(record, owner)) return false;
      const next: StoredTake = {
        ...record,
        updatedAt: Date.now(),
        revision: (record.revision ?? 0) + 1,
      };
      if (clientMessageId) next.clientMessageId = clientMessageId;
      else delete next.clientMessageId;
      takes.put(next);
      return true;
    });
    if (updated) {
      notify();
      return true;
    }
  }
  return false;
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
  notifyHere();
  try {
    const claimed = await claimVoiceTake(id, async () => {
      const owner = getLocalSnapshotPrincipal();
      if (!owner) return false;
      const generation = readGenerationFor(owner);
      let stored: VoiceTake | null = null;
      for (const opener of openersForOwner(owner)) {
        const candidate = await withDbStores(opener, 'readonly', async (takes) => {
          const record = await settle(takes.get(id) as IDBRequest<StoredTake | undefined>);
          if (!owned(record, owner)) return null;
          return hydrateVoiceTake(record);
        });
        if (candidate) {
          stored = candidate;
          break;
        }
      }
      // Checked again right before the words go anywhere: the reader may have changed meanwhile.
      if (!stored || !stillReading(owner, generation) || !(await land(stored))) return false;
      await deleteVoiceTake(id);
      return true;
    });
    return claimed?.value ?? false;
  } finally {
    inFlightLandings.delete(id);
    notifyHere();
  }
}

/** Deletes a take and its audio: its words landed, or the reader discarded it. */
export async function deleteVoiceTake(id: string): Promise<void> {
  const results = await Promise.all([
    withDbStores(openMarkedDb, 'readwrite', (takes, segments) => {
      deleteTakeIn(takes, segments, id);
      return true;
    }),
    withDbStores(openLegacyDb, 'readwrite', (takes, segments) => {
      deleteTakeIn(takes, segments, id);
      return true;
    }),
  ]);
  if (results.some(Boolean)) {
    markDeleted(id);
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
    hold(id);
    notify();
    return;
  }
  live.delete(id);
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

async function deleteWhere(
  keep: (record: StoredTake) => boolean,
  openers: Array<() => Promise<IDBDatabase | null>> = [openMarkedDb, openLegacyDb],
): Promise<void> {
  const batches = await Promise.all(
    openers.map((opener) => withDbStores(opener, 'readwrite', async (takes, segments) => {
      const records = await settle(takes.getAll() as IDBRequest<StoredTake[]>);
      const deleted: string[] = [];
      for (const record of records) {
        if (keep(record)) continue;
        deleteTakeIn(takes, segments, record.id);
        deleted.push(record.id);
      }
      return deleted;
    })),
  );
  const removedIds = batches.flatMap((batch) => batch ?? []);
  if (removedIds.length > 0) {
    for (const id of removedIds) markDeleted(id);
    notify();
  }
}

// The reader's changes: a different reader deletes every other reader's takes; a sign-out or
// revocation (which advances the shared sign-out generation and clears the reader) deletes all.
let wipe: Promise<void> = Promise.resolve();
let pendingDepartingOwner: string | null = null;

/** Deletes takes stored before a sign-out for the departing home (or legacy/local
 *  takes when signing out without a remote home mark), never deleting another
 *  remote home's retained takes. */
function noteSignOut(departingOwner?: string | null): Promise<void> {
  const targetOwner = departingOwner !== undefined ? departingOwner : pendingDepartingOwner;
  pendingDepartingOwner = null;
  const parsedDeparting = parseOwnerKey(targetOwner);
  if (parsedDeparting) {
    const homeGen = readHomeVoiceSignOutGeneration(parsedDeparting.homeMark);
    wipedGeneration = readGeneration();
    deletedTakes.clear();
    wipe = deleteWhere((record) => {
      const rp = parseOwnerKey(record.principal);
      if (rp !== null) {
        return rp.homeMark !== parsedDeparting.homeMark || record.generation === homeGen;
      }
      // Unmarked/legacy takes belong to the shared generation.
      return record.generation === wipedGeneration;
    });
    return wipe;
  }
  const generation = readGeneration();
  if (generation !== wipedGeneration) {
    wipedGeneration = generation;
    deletedTakes.clear();
    wipe = deleteWhere((record) => parseOwnerKey(record.principal) !== null || record.generation === generation);
  }
  return wipe;
}

function noteHomeSignOut(homeMark: string): Promise<void> {
  const homeGen = readHomeVoiceSignOutGeneration(homeMark);
  deletedTakes.clear();
  wipe = deleteWhere((record) => {
    const rp = parseOwnerKey(record.principal);
    return rp === null || rp.homeMark !== homeMark || record.generation === homeGen;
  });
  return wipe;
}

let watching = false;
function watchReader(): void {
  if (watching || typeof window === 'undefined') return;
  watching = true;
  subscribeLocalSnapshotForget((departingOwner) => {
    pendingDepartingOwner = departingOwner;
  });
  // The sign-out waits for this before it navigates away. An authorization change or a full
  // quota clears the snapshots without moving the generation, and leaves the takes.
  registerLocalSnapshotClearHook(() => noteSignOut());
  subscribeLocalSnapshotPrincipal((next) => {
    const signedOut = pendingDepartingOwner !== null || readGeneration() !== wipedGeneration
      ? noteSignOut()
      : Promise.resolve();
    if (!next) {
      void signedOut.then(notify);
      return;
    }
    // A reader named (again): writes are allowed under the generation of now.
    principalGeneration = readGenerationFor(next);
    // Readers that read while the reader was unknown found nothing: they read again.
    // Delete another person's takes inside THIS SAME home AND another person's
    // old unmarked pre-update takes (matching master's sign-in cleanup); never
    // delete another home's marked takes or this person's own unmarked takes.
    const nextParsed = parseOwnerKey(next);
    void signedOut
      .then(() => reconcileOldVersionSignOut())
      .then(() => (nextParsed ? migrateLegacyVoiceTakesForOwner(next) : Promise.resolve()))
      .then(() =>
        deleteWhere((record) => {
          if (record.principal === next) return true;
          const recParsed = parseOwnerKey(record.principal);
          if (nextParsed) {
            if (recParsed === null) return record.principal === nextParsed.principal;
            return recParsed.homeMark !== nextParsed.homeMark;
          }
          // Bare/local owner: keep any marked remote home's takes untouched.
          return recParsed !== null;
        }),
      )
      .finally(notify);
  });
  window.addEventListener('storage', (event) => {
    if (event.key === SIGN_OUT_GENERATION_KEY) {
      void noteSignOut(null);
    } else if (event.key?.startsWith(HOME_VOICE_SIGNOUT_GEN_PREFIX)) {
      try {
        const homeMark = decodeURIComponent(event.key.slice(HOME_VOICE_SIGNOUT_GEN_PREFIX.length));
        if (homeMark) void noteHomeSignOut(homeMark);
      } catch {
        // Ignore malformed key.
      }
    }
  });
}
watchReader();
