// Tiny shared bridge between `localStore/index.ts` and `localStore/sync.ts`.
// Kept in a leaf module so tests that partially mock `lib/localStore` never
// trip over sync-only exports.

import { getLocalSnapshotPrincipal } from '../localSnapshots';

export const STORE_HIDDEN_KEY = 'avibe.local-store.hidden.v1';
export const STORE_SYNC_ENABLED_KEY = 'avibe.local-store.sync-enabled.v1';
/** Monotonic token bumped on every forget, purge, hide, or wipe so every tab
 *  (including same-window dual instances) invalidates its in-memory `hot` set. */
export const STORE_HOT_EPOCH_KEY = 'avibe.local-store.hot-epoch.v1';

let hotSeq = 0;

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
