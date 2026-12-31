// Tiny shared bridge between `localStore/index.ts` and `localStore/sync.ts`.
// Kept in a leaf module so tests that partially mock `lib/localStore` never
// trip over sync-only exports.

import { getLocalSnapshotPrincipal } from '../localSnapshots';

export const STORE_HIDDEN_KEY = 'avibe.local-store.hidden.v1';
export const STORE_SYNC_ENABLED_KEY = 'avibe.local-store.sync-enabled.v1';
/** Monotonic token bumped on full-store hide or wipe so every tab clears RAM. */
export const STORE_HOT_EPOCH_KEY = 'avibe.local-store.hot-epoch.v1';
/** Bounded ring of per-room hot invalidations so forgetting/purging one room
 *  drops only that room in other tabs instead of emptying unrelated hot chats. */
export const STORE_HOT_DROP_KEY = 'avibe.local-store.hot-drop.v1';

const MAX_HOT_DROP_ENTRIES = 32;
let hotSeq = 0;

type HotDropEntry = { token: string; ids: string[] };

function readStorageKey(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStorageKey(key: string, value: string | null): void {
  try {
    if (value === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, value);
  } catch {
    // Best-effort mirror; IDB `meta` remains authoritative.
  }
}

export function setLocalStoreHiddenMirror(reader: string | null): void {
  writeStorageKey(STORE_HIDDEN_KEY, reader);
}

export function isLocalStoreHidden(reader: string | null = getLocalSnapshotPrincipal()): boolean {
  if (!reader) return false;
  return readStorageKey(STORE_HIDDEN_KEY) === reader;
}

export function setLocalStoreSyncEnabledMirror(reader: string | null): void {
  writeStorageKey(STORE_SYNC_ENABLED_KEY, reader);
}

export function isLocalStoreSyncEnabledMirrored(reader: string | null): boolean {
  return Boolean(reader && readStorageKey(STORE_SYNC_ENABLED_KEY) === reader);
}

export function readLocalStoreHotEpoch(): string {
  return readStorageKey(STORE_HOT_EPOCH_KEY) ?? '';
}

export function bumpLocalStoreHotEpoch(): string {
  hotSeq += 1;
  const next = `${Date.now()}:${hotSeq}:${Math.random().toString(36).slice(2, 8)}`;
  writeStorageKey(STORE_HOT_EPOCH_KEY, next);
  return next;
}

function parseHotDropLog(): HotDropEntry[] {
  const raw = readStorageKey(STORE_HOT_DROP_KEY);
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is HotDropEntry =>
        Boolean(entry && typeof entry.token === 'string' && Array.isArray(entry.ids)),
    );
  } catch {
    return [];
  }
}

export function readLatestHotDropToken(): string {
  const entries = parseHotDropLog();
  return entries.length > 0 ? entries[entries.length - 1]!.token : '';
}

export function recordLocalStoreHotDrops(ids: readonly string[]): string {
  if (ids.length === 0) return readLatestHotDropToken();
  hotSeq += 1;
  const token = `${Date.now()}:${hotSeq}:${Math.random().toString(36).slice(2, 8)}`;
  const unique = [...new Set(ids)];
  const next = [...parseHotDropLog(), { token, ids: unique }].slice(-MAX_HOT_DROP_ENTRIES);
  writeStorageKey(STORE_HOT_DROP_KEY, JSON.stringify(next));
  return token;
}

/** Return room ids dropped since `seenToken`, or `'clear_all'` if the ring
 *  wrapped past `seenToken` so the caller should conservatively clear RAM. */
export function readLocalStoreHotDropsSince(
  seenToken: string,
): { token: string; clearAll: boolean; ids: string[] } {
  const entries = parseHotDropLog();
  if (entries.length === 0) return { token: seenToken, clearAll: false, ids: [] };
  const latest = entries[entries.length - 1]!.token;
  if (latest === seenToken) return { token: seenToken, clearAll: false, ids: [] };
  if (!seenToken) {
    const ids = entries.flatMap((entry) => entry.ids);
    return { token: latest, clearAll: entries.length >= MAX_HOT_DROP_ENTRIES, ids };
  }
  const idx = entries.findIndex((entry) => entry.token === seenToken);
  if (idx < 0) {
    return { token: latest, clearAll: true, ids: [] };
  }
  const ids = entries.slice(idx + 1).flatMap((entry) => entry.ids);
  return { token: latest, clearAll: false, ids };
}

let authCheckHook: (() => Promise<void>) | null = null;

/** Register the Phase 2 visibility check hook run on `authorization.changed`
 *  when the instance supports Phase 2 sync (D8). */
export function registerLocalStoreAuthCheckHook(hook: () => Promise<void>): () => void {
  authCheckHook = hook;
  return () => {
    if (authCheckHook === hook) authCheckHook = null;
  };
}

export function getLocalStoreAuthCheckHook(): (() => Promise<void>) | null {
  return authCheckHook;
}
